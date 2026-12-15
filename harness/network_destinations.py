"""A network shell command's expected destinations (best effort), and the hosts the sandbox egress proxy saw it reach.

`destinations(command)` reads them from the command text: every URL in it, `git` remotes (`clone`, `fetch`, `pull`,
`push`, `ls-remote`), the targets of `curl` and `wget`, and the package indexes of installs: `pip` (`python -m pip`,
`uv pip`) uses `pypi.org` and `files.pythonhosted.org` unless `--index-url`/`-i` names another index, and
`--extra-index-url` adds one; `npm`, `npx` and `pnpm` use `registry.npmjs.org` and `yarn` `registry.yarnpkg.com`,
unless `--registry` names another. The same overrides set as variables before the command (`PIP_INDEX_URL`,
`PIP_EXTRA_INDEX_URL`, `npm_config_registry`) count too.

The list holds `unknown` whenever it cannot read the command in full under its grammar, and is never empty. It reads a
part in full only when:
- it reads the words as `sh` (the sandbox's shell) does, and the text holds no shell syntax it does not expand or that
  shells read differently: a variable or command substitution, a backquote, a glob (`?`, `*`, `[`), a brace, a
  parenthesis, a here-document or here-string, a line continuation, a control character, `&>`, a file descriptor
  number other than one unquoted ASCII digit, a quoted `name=`, or a leading `~`;
- its program is one it models: `curl`, `wget`, `git` with an explicit remote, `pip` installs, `npm`, `pnpm` and `yarn`
  installs, or a program that opens no connection (`cd`, `echo`, `ls`, `mkdir`, `cat`, `tar`, `cp`, `mv`, `rm` and a
  few more), run by its plain name;
- every option is one it knows, and every operand matches its program's grammar as a whole word (`_URL_WORD`, `_BARE`,
  `_SCP`, `_REQUIREMENT`, `_NAMED_URL`, `_PACKAGE`): any `::` in a git remote, a curl URL holding `{}` or `[]` without
  `-g`/`--globoff`, or a pip name ending like a local archive is not read. A search for URLs inside a word only adds
  the hosts it finds; it never stands in for reading the word.

It is best effort: it assumes the container's programs, Python environment and configuration are as built, and an
earlier command, or an earlier part of the same command line, can change them. It is what the command text says, not what files the command reads (configuration
such as `.curlrc`, `.gitconfig`, `.npmrc` or `pip.conf`, lock files and manifests, a repository's hooks), nor where a
server redirects it or what code an install runs. The proxy's record of the hosts reached is the authoritative one.
Every entry is a lower-case host name, an IP address, or `unknown`, so it carries no markup.

`proxy_connections(log, source)` turns the egress proxy's log lines (`harness/egress_proxy.py`) from one source
address into connection records; the sandbox reads them for one network command into the `ConnectionLog` that
`CONNECTIONS` holds while the command runs."""
from __future__ import annotations

import ipaddress
import re
from contextvars import ContextVar
from dataclasses import dataclass, field
from collections.abc import Callable, Sequence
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
# The grammars a word must match as a whole for the list to read it; each is matched with `fullmatch`, ASCII only.
# A URL: an allowed scheme, `[user[:password]@]host[:port]`, then nothing or a path, query or fragment. The authority
# holds no quote, angle bracket, backquote, backslash, percent sign, second `@` or space, so every URL parser takes
# the same host from it.
_AUTHORITY = (r"(?:[A-Za-z0-9._~-]+(?::[A-Za-z0-9._~-]*)?@)?(?P<host>[A-Za-z0-9._-]+|\[[0-9A-Fa-f:.]+\])"
              r"(?::[0-9]{1,5})?")
_URL_WORD = re.compile(rf"(?P<scheme>[a-z][a-z0-9+.-]*)://{_AUTHORITY}(?P<rest>[/?#][\x21-\x7e]*)?", re.ASCII)
# A bare download target (`curl example.com/x`): a dotted name ending in a letter label, or an IPv4 address.
_BARE = re.compile(r"(?P<host>(?:[A-Za-z0-9-]+\.)+[A-Za-z][A-Za-z0-9-]*\.?|[0-9]{1,3}(?:\.[0-9]{1,3}){3})"
                   r"(?::[0-9]{1,5})?(?:/[\x21-\x7e]*)?", re.ASCII)
# Any URL inside a word: only to add the hosts a word names, never to read the word.
_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>`]+")
# A git remote in scp form (`user@host:path`).
_SCP = re.compile(r"(?:[A-Za-z0-9._-]+@)?(?P<host>[A-Za-z0-9.-]+):[\x21-\x7e]+", re.ASCII)
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=", re.ASCII)
# A pip requirement by name, with extras and version clauses, and one by name at a URL (`name @ url`); an npm
# package by name, with a version or tag.
_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?(?:\[[A-Za-z0-9._, -]*\])?"
_REQUIREMENT = re.compile(rf"{_NAME}(?: *(?:~=|===|==|!=|<=|>=|<|>) *[A-Za-z0-9.*+!_-]+)?"
                          r"(?: *, *(?:~=|===|==|!=|<=|>=|<|>) *[A-Za-z0-9.*+!_-]+)*", re.ASCII)
_NAMED_URL = re.compile(rf"{_NAME} *@ *(?P<url>[\x21-\x7e]+)", re.ASCII)
_PACKAGE = re.compile(r"(?:@[a-z0-9][a-z0-9._~-]*/)?[a-z0-9][a-z0-9._~-]*(?:@[A-Za-z0-9._^~-]+)?", re.ASCII)
# pip installs a word ending in one of these from that local file, running its build.
_ARCHIVES = (".whl", ".zip", ".tar.gz", ".tgz", ".tar.bz2", ".tbz", ".tar.xz", ".txz", ".tlz", ".tar.lz",
             ".tar.lzma", ".tar")
_WEB = ("http", "https")
_GIT_SCHEMES = ("http", "https", "ssh", "git")
_PIP_SCHEMES = ("http", "https", "git+http", "git+https", "git+ssh")

# Shell syntax the list does not expand, outside quotes; inside double quotes only `$` and the backquote expand.
_UNQUOTED_SPECIAL = set("$`?*[]{}()")
_SEPARATORS = ";&|\n"
_REDIRECTIONS = ("<<<", "<<-", "<<", ">>", ">&", "<&", ">|", "<>", ">", "<")
# Variables a modelled program reads for its index or registry; any other assignment can change where it connects.
_INDEX_VARIABLES = {"PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL", "npm_config_registry", "NPM_CONFIG_REGISTRY",
                    "YARN_REGISTRY"}
_WRAPPERS = {"sudo", "env", "command", "exec", "nohup", "time"}
# Programs that open no connection, whatever their options.
_OFFLINE = {"cd", "echo", "printf", "ls", "pwd", "mkdir", "cat", "cp", "mv", "rm", "ln", "touch", "chmod", "true",
            "false", "head", "tail", "wc", "unzip", "gzip", "gunzip", "sha256sum"}


@dataclass(frozen=True)
class _Options:
    """The options of one program the list knows: flags, and options that take a value. `targets` are options whose
    value is a download target. Short options cluster (`-fsS`); a short one that takes a value takes the rest of its
    cluster or the next word."""
    short_flags: str = ""
    short_values: str = ""
    long_flags: frozenset[str] = frozenset()
    long_values: frozenset[str] = frozenset()
    targets: frozenset[str] = frozenset()

    def read(self, words: list[str], seen: set[str] | None = None,
             values: dict[str, list[str]] | None = None) -> tuple[list[str], bool]:
        """(the operands of `words`, whether every option is one this knows). Each known flag given is added to
        `seen` (`-g`, `--globoff`), and each value of an option that takes one to `values`, under the option's name
        as given (`-i`, `--index-url`), in each form: `-iVALUE`, `-qi VALUE`, `--name=VALUE`, `--name VALUE`."""
        seen = set() if seen is None else seen
        values = {} if values is None else values
        operands: list[str] = []
        known = True
        i = 0
        while i < len(words):
            word = words[i]
            i += 1
            if word == "--":
                operands += words[i:]
                break
            if word.startswith("--"):
                name, eq, value = word.partition("=")
                if name in self.targets:
                    operands.append(value if eq else (words[i] if i < len(words) else ""))
                    i += 0 if eq else 1
                elif name in self.long_values:
                    values.setdefault(name, []).append(value if eq else (words[i] if i < len(words) else ""))
                    i += 0 if eq else 1
                elif name not in self.long_flags or eq:
                    known = False
                else:
                    seen.add(name)
            elif word.startswith("-") and len(word) > 1:
                for j, letter in enumerate(word[1:], 1):
                    if letter in self.short_values:
                        last = j == len(word) - 1
                        values.setdefault("-" + letter, []).append(
                            (words[i] if i < len(words) else "") if last else word[j + 1:])
                        i += 1 if last else 0
                        break
                    if letter not in self.short_flags:
                        known = False
                        break
                    seen.add("-" + letter)
            else:
                operands.append(word)
        return operands, known


def _names(text: str) -> frozenset[str]:
    return frozenset(text.split())


_CURL = _Options(
    short_flags="sSfkvqiIOJRgG#46NZ:", short_values="oHduAXFTbcwmerCYyz",
    long_flags=_names("--silent --show-error --fail --fail-with-body --fail-early --insecure --verbose --include "
                      "--head --remote-name --remote-name-all --remote-header-name --remote-time --create-dirs "
                      "--compressed --globoff --get --http1.0 --http1.1 --http2 --no-progress-meter --progress-bar "
                      "--ipv4 --ipv6 --tlsv1.2 --tlsv1.3 --no-buffer --parallel --next"),
    long_values=_names("--output --header --data --data-raw --data-binary --data-urlencode --data-ascii --json --user "
                       "--user-agent --referer --request --form --form-string --upload-file --cookie --cookie-jar "
                       "--write-out --max-time --retry --retry-delay --retry-max-time --cacert --cert --key --range "
                       "--continue-at --output-dir --connect-timeout --limit-rate --max-filesize --oauth2-bearer "
                       "--time-cond --speed-limit --speed-time"),
    targets=_names("--url"))
_WGET = _Options(
    short_flags="qvcNxSk46", short_values="OoaPUTtwnQ",
    long_flags=_names("--quiet --verbose --no-verbose --continue --timestamping --no-clobber --no-directories "
                      "--force-directories --server-response --no-check-certificate --show-progress "
                      "--content-disposition --inet4-only --inet6-only --spider --no-cache --no-host-directories"),
    long_values=_names("--output-document --output-file --append-output --directory-prefix --user-agent --header "
                       "--tries --timeout --wait --user --password --post-data --post-file --method --body-data "
                       "--body-file --progress --max-redirect --read-timeout --connect-timeout --dns-timeout "
                       "--limit-rate --quota --waitretry --cut-dirs"))
_GIT_GLOBAL = _Options(short_flags="P", short_values="C",
                       long_flags=_names("--no-pager --no-replace-objects --literal-pathspecs"))
_GIT = {
    "clone": _Options(short_flags="qvn", short_values="bo",
                      long_flags=_names("--quiet --verbose --progress --no-progress --no-checkout --bare "
                                        "--single-branch --no-single-branch --no-tags --sparse"),
                      long_values=_names("--depth --branch --filter --shallow-since --shallow-exclude --origin")),
    "fetch": _Options(short_flags="qvtpf", long_flags=_names("--quiet --verbose --progress --tags --no-tags --prune "
                                                             "--force --dry-run --unshallow"),
                      long_values=_names("--depth --shallow-since --shallow-exclude")),
    "pull": _Options(short_flags="qv", long_flags=_names("--quiet --verbose --progress --ff --no-ff --ff-only "
                                                         "--rebase --no-rebase --tags --no-tags --prune --force"),
                     long_values=_names("--depth")),
    "push": _Options(short_flags="qvnuf", long_flags=_names("--quiet --verbose --progress --tags --dry-run "
                                                            "--set-upstream --force --force-with-lease")),
    "ls-remote": _Options(short_flags="qth", long_flags=_names("--quiet --heads --tags --refs --exit-code")),
}
_PIP = _Options(
    short_flags="UqvI", short_values="itd",
    long_flags=_names("--upgrade --user --quiet --verbose --no-deps --pre --no-cache-dir --force-reinstall "
                      "--ignore-installed --no-build-isolation --break-system-packages --disable-pip-version-check "
                      "--require-hashes --dry-run --no-input --prefer-binary --no-warn-script-location --no-compile "
                      "--compile"),
    long_values=_names("--index-url --extra-index-url --target --prefix --root --dest --only-binary --no-binary "
                       "--progress-bar --timeout --retries --python-version --platform --implementation --abi "
                       "--upgrade-strategy"))
_NPM = _Options(
    short_flags="DSEOPgsf",
    long_flags=_names("--save-dev --save --save-exact --save-optional --save-prod --no-save --global --production "
                      "--no-audit --no-fund --legacy-peer-deps --strict-peer-deps --silent --quiet --ignore-scripts "
                      "--frozen-lockfile --prefer-offline --force --no-optional --dev --exact"),
    long_values=_names("--omit --include --loglevel --registry"))
_TAR = _Options(
    short_flags="cxtruvzjJpkmOaSh", short_values="fC",
    long_flags=_names("--extract --create --list --verbose --gzip --gunzip --ungzip --bzip2 --xz --zstd "
                      "--no-same-owner --no-same-permissions --keep-old-files --overwrite --touch --wildcards"),
    long_values=_names("--file --directory --strip-components --exclude"))
_PIP_INSTALLS = {"install", "download", "wheel"}
_NPM_INSTALLS = {"install", "i", "ci", "add", "update", "up", "upgrade"}
_NPM_RUNS = {"exec", "x", "dlx", "create", "init"}   # fetch a package and run it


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
    if re.fullmatch(r"\d+|0x[0-9a-f]*", host.rsplit(".", 1)[-1]):
        return None              # a URL parser reads it as an IPv4 number (`0x7f000001`, `1.2.3`), not as this name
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


class _Word(str):
    """A word with its quotes removed; `plain` is how many of its first characters come before any quoting or
    escaping (an empty quote, `''`, counts: sh then reads no assignment or file descriptor number in it)."""
    plain: int


@dataclass
class _Lexed:
    """A command read the way `sh` (the sandbox's shell) splits it: its simple commands' words (quotes removed;
    redirections and comments dropped), the text of its comments, and whether it holds shell syntax this list does
    not expand or that shells read differently."""
    segments: list[list[_Word]] = field(default_factory=lambda: [[]])
    comments: list[str] = field(default_factory=list)
    unread: bool = False


def _lex(command: str) -> _Lexed | None:
    """`command` as `_Lexed`, or None when a quote is not closed."""
    out = _Lexed()
    word: str | None = None      # the word being read; None between words
    plain = 0                    # how many of its first characters come before any quoting or escaping
    quoting = False              # whether any part of it was quoted or escaped, an empty quote (`''`) included
    redirection = False          # the next word is a redirection's target
    i, n = 0, len(command)

    def add(text: str, quoted: bool) -> None:
        nonlocal word, plain, quoting
        if word is None:
            word, plain, quoting = "", 0, False
        quoting = quoting or quoted
        if not quoting:
            plain += len(text)
        word += text

    def end_word() -> None:
        nonlocal word, redirection
        if word is None:
            return
        if redirection:
            out.unread = out.unread or "/dev/tcp" in word or "/dev/udp" in word
            redirection = False
        else:
            lexed = _Word(word)
            lexed.plain = plain
            out.segments[-1].append(lexed)
        word = None

    while i < n:
        c = command[i]
        if (c < " " and c not in "\t\n") or c == "\x7f":
            out.unread = True
        if c in " \t":
            end_word()
            i += 1
        elif c == "#" and word is None:
            end = command.find("\n", i)
            end = n if end < 0 else end
            out.comments.append(command[i + 1:end])
            i = end
        elif c in "<>":
            if word is not None and word.isdigit():
                if not quoting and len(word) == 1 and word in "0123456789":
                    word = None      # a file descriptor number (`2>`), not an argument
                else:
                    out.unread = True    # quoted, escaped, several or non-ASCII digits: shells read them apart
            end_word()
            operator = next(op for op in _REDIRECTIONS if command.startswith(op, i))
            out.unread = out.unread or redirection or operator.startswith("<<")
            redirection = True
            i += len(operator)
        elif c in _SEPARATORS:
            end_word()
            out.unread = out.unread or redirection
            out.unread = out.unread or (c == "&" and command[i + 1:i + 2] == ">")   # `&>`: sh runs in the background
            redirection = False
            out.segments.append([])
            i += 1
        elif c == "\\":
            if i + 1 >= n or command[i + 1] == "\n":
                out.unread = True    # a line continuation joins words the list would read apart
                i += 2
                continue
            add(command[i + 1], True)
            i += 2
        elif c == "'":
            end = command.find("'", i + 1)
            if end < 0:
                return None
            add(command[i + 1:end], True)
            i = end + 1
        elif c == '"':
            j, text = i + 1, ""
            while j < n and command[j] != '"':
                d = command[j]
                if d in "$`":
                    out.unread = True
                if d == "\\" and j + 1 < n and command[j + 1] in '$`"\\\n':
                    out.unread = out.unread or command[j + 1] == "\n"
                    text += command[j + 1]
                    j += 2
                    continue
                text += d
                j += 1
            if j >= n:
                return None
            add(text, True)
            i = j + 1
        else:
            out.unread = out.unread or c in _UNQUOTED_SPECIAL
            out.unread = out.unread or (c == "~" and word is None)   # a home directory sh puts in its place
            add(c, False)
            i += 1
    end_word()
    out.unread = out.unread or redirection
    out.segments = [s for s in out.segments if s]
    return out


def _url_host(word: str, schemes: tuple[str, ...]) -> str | None:
    """The host of `word` when the whole word is a URL with one of `schemes` (see `_URL_WORD`), else None."""
    match = _URL_WORD.fullmatch(word)
    return _host(match.group("host")) if match and match.group("scheme") in schemes else None


def _override(values: list[str]) -> tuple[list[str | None], bool]:
    """(hosts of the index or registry URLs `values`, whether one of them is not a URL the list reads: a variable,
    say, or more than one URL)."""
    hosts = [_url_host(value, _WEB) for value in values]
    return [h for h in hosts if h is not None], None in hosts


# Each reader takes (program name, its words after the name, the variables set before it) and returns (the hosts it
# adds, whether it read the call in full). The URLs in every word are added apart from these.
_Reader = Callable[[str, list[str], dict[str, str]], tuple[list[str | None], bool]]


def _download(name: str, rest: list[str], env: dict[str, str]) -> tuple[list[str | None], bool]:
    seen: set[str] = set()
    operands, full = (_CURL if name == "curl" else _WGET).read(rest, seen)
    # curl reads `{}` and `[]` in a URL as a pattern of several URLs unless globbing is off (for every URL: `--next`
    # starts options anew).
    patterns = name == "curl" and not ({"-g", "--globoff"} & seen and "--next" not in seen)
    hosts: list[str | None] = []
    for word in operands:
        bare = _BARE.fullmatch(word)
        host = _url_host(word.replace(" ", "%20"), _WEB) or (_host(bare.group("host")) if bare else None)
        if host is None or (patterns and any(c in word for c in "{}[]")):
            full = False             # curl and wget read any other word as a host too
        else:
            hosts.append(host)
    return hosts, full and bool(operands)


def _git(name: str, rest: list[str], env: dict[str, str]) -> tuple[list[str | None], bool]:
    i, full = 0, True
    while i < len(rest) and rest[i].startswith("-"):
        _, known = _GIT_GLOBAL.read(rest[i:i + 1])
        full = full and known
        i += 2 if rest[i] == "-C" else 1
    if i >= len(rest) or rest[i] not in _GIT:
        return [], False
    operands, known = _GIT[rest[i]].read(rest[i + 1:])
    if not operands:
        return [], False             # a configured remote
    remote = operands[0]
    if "::" in remote:
        return [], False             # `transport::address` hands the address to a remote helper
    if "://" in remote:
        host = _url_host(remote, _GIT_SCHEMES)
    else:
        match = _SCP.fullmatch(remote)
        host = _host(match.group("host")) if match else None   # else a remote's name or a local path
    return ([] if host is None else [host]), full and known and host is not None


def _pip_operand(word: str) -> tuple[str | None, bool]:
    """(the host a pip install operand names, whether the list reads it): a requirement by name, a URL, or a name at
    a URL. A name ending like an archive is a local file, whose build runs."""
    if _REQUIREMENT.fullmatch(word):
        return None, not word.lower().endswith(_ARCHIVES)
    named = _NAMED_URL.fullmatch(word)
    host = _url_host(named.group("url") if named else word, _PIP_SCHEMES)
    return host, host is not None


def _pip(name: str, rest: list[str], env: dict[str, str]) -> tuple[list[str | None], bool]:
    if not rest or rest[0] not in _PIP_INSTALLS:
        return [], False
    values: dict[str, list[str]] = {}
    operands, full = _PIP.read(rest[1:], values=values)
    index = values.get("-i", []) + values.get("--index-url", []) + [env[k] for k in ("PIP_INDEX_URL",) if k in env]
    extra = values.get("--extra-index-url", []) + [env[k] for k in ("PIP_EXTRA_INDEX_URL",) if k in env]
    named, unclear = _override(index + extra)
    hosts: list[str | None] = []
    for word in operands:
        host, read = _pip_operand(word)
        full = full and read
        hosts += [] if host is None else [host]
    return ([] if index else list(PYPI_HOSTS)) + named + hosts, full and not unclear and bool(operands)


def _npm(name: str, rest: list[str], env: dict[str, str]) -> tuple[list[str | None], bool]:
    default: list[str | None] = [YARN_HOST if name == "yarn" else NPM_HOST]
    values: dict[str, list[str]] = {}
    operands, full = _NPM.read(rest, values=values)   # option values are taken first, never as the subcommand
    sub = operands[0] if operands else ""
    if name == "npx" or sub in _NPM_RUNS:
        return default, False
    if not (sub in _NPM_INSTALLS or (name == "yarn" and sub == "")):
        return [], False             # a script, or a command the list does not read
    registry = values.get("--registry", []) + [
        env[k] for k in ("npm_config_registry", "NPM_CONFIG_REGISTRY", "YARN_REGISTRY") if k in env]
    named, unclear = _override(registry)
    full = full and not unclear and all(_PACKAGE.fullmatch(w) for w in operands[1:])
    return (named if registry else default), full


def _tar(name: str, rest: list[str], env: dict[str, str]) -> tuple[list[str | None], bool]:
    words = list(rest)
    if words and not words[0].startswith("-"):
        words[0] = "-" + words[0]    # the old form: `tar xzf a.tgz`
    _, full = _TAR.read(words)
    return [], full and not any(":" in w for w in rest)   # `host:file` names a remote archive


def _offline(name: str, rest: list[str], env: dict[str, str]) -> tuple[list[str | None], bool]:
    return [], True


_READERS: dict[str, _Reader] = {
    "curl": _download, "wget": _download, "git": _git, "pip": _pip, "pip3": _pip, "npm": _npm, "pnpm": _npm,
    "yarn": _npm, "npx": _npm, "tar": _tar, **{name: _offline for name in _OFFLINE}}


def _program(words: Sequence[str]) -> tuple[dict[str, str], list[str], bool]:
    """(the variables set before the program, `words` from the program on, whether the list reads that prefix in
    full: only index and registry variables, and wrappers without options)."""
    env: dict[str, str] = {}
    full = True
    i = 0
    while i < len(words):
        word = words[i]
        if (match := _ASSIGNMENT.match(word)) and match.end() <= getattr(word, "plain", len(word)):
            key, _, value = word.partition("=")   # sh reads a word as an assignment only when its `name=` is unquoted
            env[key] = value
            full = full and key in _INDEX_VARIABLES
        elif word in _WRAPPERS:
            full = full and not (i + 1 < len(words) and words[i + 1].startswith("-"))
        else:
            break
        i += 1
    return env, list(words[i:]), full


def _segment(words: Sequence[str]) -> tuple[list[str | None], bool]:
    """(the hosts this simple command names, whether the list reads it in full)."""
    hosts: list[str | None] = [host for word in words for host in _url_hosts(word)]
    env, words, full = _program(words)
    if not words:
        return hosts, False          # a bare assignment
    name, rest = words[0], words[1:]     # a program by its path (`./curl`) is no reader's name
    if name in ("python", "python3") and rest[:2] == ["-m", "pip"]:
        name, rest = "pip", rest[2:]
    elif name == "uv" and rest[:1] == ["pip"]:
        name, rest = "pip", rest[1:]
    reader = _READERS.get(name)
    if reader is None:
        return hosts, False
    named, known = reader(name, rest, env)
    first = name in ("pip", "pip3", "npm", "pnpm", "yarn", "npx")   # an install's index before the URLs it names
    return (named + hosts if first else hosts + named), full and known


def destinations(command: str) -> list[str]:
    """The hosts `command` is expected to contact, in the order it names them, with `unknown` whenever the list cannot
    read it in full under its grammar (see the module docstring). Never empty."""
    lexed = _lex(command or "")
    found: list[str] = []
    unknown = True
    named: list[str | None] = []
    if lexed is None:                # a quote is not closed: still show any plain URL
        named = [host for word in (command or "").split() for host in _url_hosts(word)]
    else:
        unknown = lexed.unread
        for words in lexed.segments:
            hosts, full = _segment(words)
            unknown = unknown or not full
            named += hosts
        named += [host for text in lexed.comments for host in _url_hosts(text)]   # never run; shown all the same
    for host in named:
        if host is None:
            unknown = True           # the text names a host this list can't show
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


# The source and host of the request that closes a network command's window: no session container has this address.
CLOSING_SOURCE = "127.0.0.1"


# The closing request, run by the proxy image's own Python inside its container: argv 1 is the port it asks for, argv 2
# the port the proxy listens on.
CLOSING_REQUEST = (
    "import socket, sys\n"
    f"s = socket.create_connection(('{CLOSING_SOURCE}', int(sys.argv[2])), 10)\n"
    f"s.sendall(b'CONNECT {CLOSING_SOURCE}:%d HTTP/1.1\\r\\n\\r\\n' % int(sys.argv[1]))\n"
    "s.recv(64)\n")


def closing_request(proxy: str, port: int, listen: int) -> list[str]:
    """The command that makes the closing request inside the egress proxy's container `proxy` (never a session
    container): a CONNECT to `port`, which the proxy listening on `listen` refuses and logs."""
    return ["docker", "exec", "-w", "/", proxy, "python", "-I", "-c", CLOSING_REQUEST, str(port), str(listen)]


def before_closing(log: str, port: int) -> str | None:
    """The lines of `log` before the closing request's line (a CONNECT from and to `CLOSING_SOURCE` port `port`, made
    from inside the proxy after the command ended), or None when that line is not in it yet."""
    lines = log.splitlines()
    for i, line in enumerate(lines):
        parts = line.strip().split(" ", 4)
        if len(parts) == 5 and parts[1:4] == [CLOSING_SOURCE, CLOSING_SOURCE, str(port)]:
            return "\n".join(lines[:i])
    return None


@dataclass
class ConnectionLog:
    """What one network command reached through the proxy. `recorded` once the proxy's log was read up to a line
    written after the command ended; `partial` when it was read but that line was not seen, so the command's last
    lines may be missing; `error` says why it is not recorded."""
    connections: list[dict] = field(default_factory=list)
    recorded: bool = False
    partial: bool = False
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
                "partial": self.partial, "connections": self.connections, "truncated": self.truncated}
        if not self.recorded:
            data["error"] = self.error or "the sandbox did not report its connections"
        return data


# The ConnectionLog of the network command running in this task, if its caller wants one (`Runner._execute`).
CONNECTIONS: ContextVar[ConnectionLog | None] = ContextVar("network_connections", default=None)
