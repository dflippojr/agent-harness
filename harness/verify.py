"""Summarizing verify tool: parse check logs into a bounded failure list.

Configured commands are owner-trusted and run with network=false through the existing
sandbox path. The model-facing result is rendered text only; structured JSON is for
tests and tool_result events. Pytest parsing is tested against `--tb=short -ra`.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections import OrderedDict

from .fileops import CUT_MARK, TIME_OUT_NOTE, ToolError
from .log_locations import lines_of

PYTEST_CMD = re.compile(r"\bpytest\b")
PYTEST_LOCATION = re.compile(r"^(\S+?):(\d+):\s+in\s+(\S+)", re.M)
# With one space, as pytest writes it: a captured log record pads its level, and can name a test further on.
PYTEST_WORD = re.compile(r"(FAILED|ERROR) (?=\S)")
PYTEST_FILE = re.compile(r"\.\w+$")       # the end of a file's name
# The line that ends a run of pytest, without its frame of `=`: the numbers in a fixed order, and the time.
PYTEST_RESULT = re.compile(r"(?:no tests ran|\d+ (?:failed|passed|skipped|deselected|xfailed|xpassed|warnings?|errors?|rerun|"
                           r"subtests)\b).* in \d[\d.]*s(?: \([^()]*\))?$")
PYTEST_FAILED = re.compile(r"\b[1-9]\d* (?:failed|errors?)\b")
SUMMARY = "short test summary info"
# What the lines of pytest's list begin with.
LIST_WORDS = ("FAILED", "ERROR", "SKIPPED", "XFAIL", "XPASS", "PASSED", "RERUN", "SUBFAILED", "SUBPASSED", "SUBSKIPPED")
MESSAGE = re.compile(r"(?= - )")          # where a message can begin
COLLECTING = " ERROR collecting "         # over the traceback of a file or folder that could not be read, with its whole name
SKIP, PLAIN, LISTED, CERTAIN = range(4)     # how far a line can be taken for one of the list: see `_places`
PYTEST_SECTIONS = ("test session starts", "ERRORS", "FAILURES", "XFAILURES", "PASSES", "XPASSES")
GENERIC_LINE = re.compile(r"(?i)(error|fail)")
# Timings ("1.23s", "45ms"), PIDs, and hex addresses must not split otherwise-identical failures.
TIME_RE = re.compile(r"\b\d+\.\d+s\b|\b\d+\s*ms\b", re.I)
HEX_RE = re.compile(r"\b0x[0-9a-fA-F]+\b")

ARTIFACT_FOOTER = ("... (output truncated; {total} characters total; "
                   "recover with read_artifact(artifact_id={artifact_id}, start=0, end=20000))")


class ToolOutput:
    """A tool result that may attach the untruncated raw content for artifact storage, and the taint sources (kind,
    origin) its content passes to the session that receives it (#794, #795)."""

    def __init__(self, text: str, *, artifact_content: str | None = None, extra: dict | None = None,
                 taint: list[tuple[str, str]] | None = None):
        self.text = text
        self.artifact_content = artifact_content
        self.extra = extra or {}
        self.taint = list(taint or [])


def infer_parser(check) -> str:
    parser = str(getattr(check, "parser", "") or "").strip().lower()
    if parser in ("pytest", "generic"):
        return parser
    return "pytest" if PYTEST_CMD.search(getattr(check, "command", "") or "") else "generic"


def over_harness_limit(code: int, output: str) -> bool:
    """Whether the harness's own limit ended a command, by the note that the sandbox and the Mac runner add then: a
    command with a limit of its own can end with 124 too."""
    return code == 124 and output.rpartition("\n")[2].startswith(TIME_OUT_NOTE)


def _is_word(ch: str) -> bool:
    return ch == "_" or ch.isalnum()


def _replace_pids(text: str) -> str:
    """Replace ``pid[=:] digits`` with ``pid=<pid>`` in one left-to-right pass (no backtracking)."""
    n = len(text)
    out: list[str] = []
    i = 0
    while i < n:
        if ((text[i] == "p" or text[i] == "P")
                and i + 2 < n
                and (text[i + 1] == "i" or text[i + 1] == "I")
                and (text[i + 2] == "d" or text[i + 2] == "D")
                and (i == 0 or not _is_word(text[i - 1]))):
            j = i + 3
            while j < n and text[j].isspace():
                j += 1
            if j < n and text[j] in "=:":
                j += 1
            while j < n and text[j].isspace():
                j += 1
            k = j
            while k < n and text[k].isdigit():
                k += 1
            if k > j and (k == n or not _is_word(text[k])):
                out.append("pid=<pid>")
                i = k
                continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _after_a_file(text: str, end: int) -> bool:
    return PYTEST_FILE.search(text, max(0, end - 20), end) is not None


def _split_unread(text: str, certain: bool) -> tuple[str, str]:
    """(name, message) of an `ERROR` line for a file or a folder that could not be read; ('', '') where that can't be told.
    Its message can name a test, and its name can have spaces. Without the title that gives the name, a name with a space
    is only taken from a `certain` line: elsewhere `ERROR my tests - no` can be any text. A name with both a space and
    ` - ` can then be cut at the wrong ` - `."""
    name = text.find("::")
    first = text.find(" - ", 0, name if name >= 0 else len(text))
    if first >= 0 and (" " not in text[:first] or (certain or name >= 0) and _after_a_file(text, first)):
        return text[:first], text[first + 3:].strip()
    if name >= 0 or not certain or " " not in text:
        return "", ""
    end = first
    while end >= 0 and not _after_a_file(text, end):
        end = text.find(" - ", end + 3)
    end = first if end < 0 else end
    return (text, "") if end < 0 else (text[:end], text[end + 3:].strip())


def _split_node_id(text: str) -> tuple[str, str]:
    """(node id, message) of a summary line after its first word, where that names a test; else ('', '').
    A file, a test and its parameters can hold spaces and ` - `, which is also what comes before the message. Parameters
    end at the first `] - `, or with the line, as pytest leaves out a message that has no room."""
    name = text.find("::")
    if name < 0 or not _after_a_file(text, name):
        return "", ""
    dash, bracket = text.find(" - ", name), text.find("[", name)
    if bracket < 0 or 0 <= dash < bracket:
        return (text, "") if dash < 0 else (text[:dash], text[dash + 3:].strip())
    end = text.find("] - ", bracket)
    if end >= 0:
        return text[:end + 1], text[end + 4:].strip()
    return (text, "") if text.endswith("]") else ("", "")


class _UnreadNames:
    """The files and folders that could not be read, from the titles over their tracebacks. A name can hold ` - `, which is
    also what comes before the message, so names and lines are compared piece by piece, each up to the next ` - `. That
    takes time in proportion to the line, however many names there are."""

    def __init__(self, lines: list[str]) -> None:
        self._names: set[str] = set()
        self._after: dict[tuple[int, str], int] = {}        # (the pieces before, by their number; a piece) -> their number
        self._whole: set[int] = set()                       # the numbers of the pieces that are a whole name
        for line in lines:
            if line[:1] == line[-1:] == "_":
                title = line.strip("_")
                if title.startswith(COLLECTING) and title.endswith(" "):
                    self._add(title[len(COLLECTING):-1])

    def _add(self, name: str) -> None:
        if name in self._names:
            return
        self._names.add(name)
        begin = pieces = 0
        for end in MESSAGE.finditer(name + " - "):
            pieces = self._after.setdefault((pieces, name[begin:end.start()]), len(self._after) + 1)
            begin = end.start()
        self._whole.add(pieces)

    def split(self, text: str) -> tuple[str, str] | None:
        """(name, message) of the longest name that `text` begins with and that ends there or before a message."""
        if text in self._names:
            return text, ""
        begin = pieces = 0
        longest = None
        for end in MESSAGE.finditer(text):
            following = self._after.get((pieces, text[begin:end.start()]))
            if following is None:
                break
            begin, pieces = end.start(), following
            longest = begin if pieces in self._whole else longest
        return None if longest is None else (text[:longest], text[longest + 3:].strip())


def _marker(line: str) -> str:
    """What a line says about the parts of a log: SUMMARY, "section", "cut", a run's result ("failed" or "passed"), or ""."""
    if line == CUT_MARK:
        return "cut"
    title = line.strip("=").strip() if line[:1] == line[-1:] == "=" else line
    if title is not line and (title == SUMMARY or title in PYTEST_SECTIONS):
        return SUMMARY if title == SUMMARY else "section"
    if PYTEST_RESULT.match(title):
        return "failed" if PYTEST_FAILED.search(title) else "passed"
    return ""


def _places(lines: list[str]) -> list[int]:
    """For each line of a log, whether it is in pytest's list of failures. LISTED: yes. CERTAIN: yes, and no message of many
    lines came before it in the list, so that it has the form of the list. SKIP: pytest never lists one there. PLAIN: that
    can't be told, and only a name without spaces counts.
    Captured output can hold anything, pytest's own headings too, and a log can lack the heading of its list (cut,
    `| tail`, `| grep`) or the result (`-qq`, a run that was stopped). What a test printed comes before the list, so the last
    heading before a result is the real one. Within the list a message can have many lines, when CI is set."""
    marks = [(n, mark) for n, line in enumerate(lines) if (mark := _marker(line))]
    marks.append((len(lines), "end"))
    out = [PLAIN] * len(lines)
    begin, before, run = 0, "", []              # the run's first line, what ended the one before it, its headings
    for n, mark in marks:
        if mark in (SUMMARY, "section"):
            run.append((n, mark))
            continue
        has_result = mark in ("failed", "passed")
        lists = [at for at, heading in run if heading == SUMMARY]
        if not run and (mark == "failed" or mark == "end" and before in ("", "cut")):
            out[begin:n] = [LISTED] * (n - begin)         # nothing but the rest of a list, for all that can be seen
        for (at, heading), (until, following) in zip(run, [*run, (n, mark)][1:], strict=True):
            if heading == SUMMARY:
                # one heading right after another: printed by a test, or a run with -qq before this one
                value = PLAIN if has_result and following == SUMMARY else LISTED
            else:       # before the first list of a finished run nothing is listed; later it can be two runs at once
                value = SKIP if has_result and lists and at < lists[0] else PLAIN
            if has_result and lists and lists[-1] < at:
                value = LISTED
            out[at:until] = [value] * (until - at)
            if heading == SUMMARY and value == LISTED:
                listed = at + 1
                while listed < until and lines[listed].startswith(LIST_WORDS):
                    out[listed] = CERTAIN
                    listed += 1
        begin, before, run = n + 1, mark, []
    return out


def _parse_pytest_summary_line(line: str, place: int = LISTED,
                               unread: _UnreadNames | None = None) -> tuple[str, str, str] | None:
    """Parse a short-summary ``FAILED``/``ERROR`` line. Linear in the line length. `unread`: see `_UnreadNames`. In a PLAIN
    `place` only those and names without spaces count, since a line from elsewhere can name a test further on."""
    word = PYTEST_WORD.match(line)
    if word is not None:
        text, error = line[word.end():].rstrip(), word[1] == "ERROR"
        named = unread.split(text) if error and unread is not None else None
        if named is not None:
            return "error", *named
        if place >= LISTED:
            nodeid, message = _split_unread(text, place == CERTAIN) if error else ("", "")
            if not nodeid:
                nodeid, message = _split_node_id(text)
            if nodeid:
                return word[1].lower(), nodeid, message
    if line.startswith("FAILED"):
        kind, start = "failed", 6
    elif line.startswith("ERROR"):
        kind, start = "error", 5
    else:
        return None
    if start >= len(line) or not line[start].isspace():
        return None
    i = start
    while i < len(line) and line[i].isspace():
        i += 1
    if i >= len(line):
        return None
    j = i
    while j < len(line) and not line[j].isspace():
        j += 1
    nodeid = line[i:j]
    if j == len(line):
        return kind, nodeid, ""
    k = j
    while k < len(line) and line[k].isspace():
        k += 1
    if k >= len(line) or line[k] != "-":
        return None
    k += 1
    if k >= len(line) or not line[k].isspace():
        return None
    while k < len(line) and line[k].isspace():
        k += 1
    return kind, nodeid, line[k:].strip()


def normalize_message(message: str) -> str:
    text = TIME_RE.sub("<time>", message)
    text = _replace_pids(text)
    return HEX_RE.sub("<hex>", text)


def parse_pytest(log: str) -> list[dict]:
    """The failures that pytest lists in `log`, in time in proportion to its length."""
    locations = [(m.group(1), int(m.group(2)), m.group(3)) for m in PYTEST_LOCATION.finditer(log)]
    found: list[dict] = []
    tests: list[tuple[str, str]] = []
    lines = log.splitlines()
    unread = _UnreadNames(lines)
    for raw, place in zip(lines, _places(lines), strict=True):
        parsed = None if place == SKIP else _parse_pytest_summary_line(raw, place, unread)
        if parsed is None:
            continue
        kind, nodeid, message = parsed
        path = nodeid.split("::", 1)[0]
        bracket = nodeid.find("[", len(path))       # its parameters can hold `::` too
        name = nodeid.rfind("::", 0, bracket if bracket >= 0 else len(nodeid))
        test = nodeid[name + 2:] if name >= 0 else ""
        tests.append((path, test))
        found.append({"kind": kind, "file": path, "line": None, "message": message or kind, "nodeid": nodeid})
    for item, line in zip(found, lines_of(tests, locations, len(log)), strict=True):
        item["line"] = line
    return found


def parse_generic(log: str) -> list[dict]:
    lines = [ln for ln in log.splitlines() if GENERIC_LINE.search(ln)]
    if not lines:
        tail = log[-2000:] if log else ""
        return [{"kind": "log", "file": "", "line": None, "message": tail}] if tail else []
    return [{"kind": "error", "file": "", "line": None, "message": ln} for ln in lines]


def _dedup(check_name: str, items: list[dict]) -> list[dict]:
    groups: OrderedDict[tuple, dict] = OrderedDict()
    for item in items:
        key = (check_name, item.get("file") or "", item.get("line"),
               normalize_message(item.get("message") or ""))
        if key not in groups:
            groups[key] = {**item, "check": check_name, "count": 1,
                           "message": item.get("message") or ""}
        else:
            groups[key]["count"] += 1
    return list(groups.values())


def render_verify(payload: dict, limit: int | None = None) -> str:
    """The summary that the agent reads. Its end is left out once it is longer than `limit` characters, as
    `bound_rendered` cuts it there."""
    checks = payload.get("checks") or []
    failures = payload.get("failures") or []
    n_fail = sum(1 for f in failures if f.get("kind") == "failed")
    n_error = sum(1 for f in failures if f.get("kind") in ("error", "log"))
    n_timeout = sum(1 for c in checks if c.get("timed_out"))
    if payload.get("ok") and not n_timeout:
        header = f"verify: all checks passed ({len(checks)} checks)"
    else:
        parts = []
        if n_fail:
            parts.append(f"{n_fail} failed")
        if n_error:
            parts.append(f"{n_error} error" + ("" if n_error == 1 else "s"))
        if n_timeout:
            parts.append(f"{n_timeout} timed out")
        header = f"verify: {', '.join(parts) or 'checks did not pass'} ({len(checks)} checks)"
    lines = [header]
    named = {f.get("check") for f in failures}
    # A timed-out check's own "[name] TIMED OUT" line already reports it; its placeholder failure is for
    # the structured payload only, so it is neither rendered nor counted again (#254).
    failures = [f for f in failures if f.get("kind") != "timeout"]
    for check in checks:
        if check.get("timed_out"):
            lines.append(f"[{check['name']}] TIMED OUT after {check.get('timeout')}s (exit 124)")
        elif check.get("code") not in (0, None) and check["name"] not in named:
            lines.append(f"[{check['name']}] exit {check['code']}")
    size = sum(map(len, lines)) + len(lines) - 1
    for item in failures:
        if limit is not None and size > limit:
            break
        loc = item.get("file") or ""
        if item.get("line"):
            loc = f"{loc}:{item['line']}" if loc else f":{item['line']}"
        repeat = f" (×{item['count']})" if item.get("count", 1) > 1 else ""
        kind = (item.get("kind") or "error").upper()
        message = item.get("message") or ""
        prefix = f"[{item.get('check')}] {kind}"
        detail = " ".join(p for p in (loc, message) if p)
        lines.append(f"{prefix} {detail}{repeat}".rstrip() if detail else f"{prefix}{repeat}")
        size += 1 + len(lines[-1])
    return "\n".join(lines)


def bound_rendered(text: str, limit: int, raw_log: str, *, artifact_available: bool = True) -> str:
    """Prefix-truncate a verify summary. A recover-with-read_artifact footer is only valid when
    the session can call that tool; runner._execute uses the same gate as run_shell."""
    if len(text) <= limit:
        return text
    if not artifact_available:
        return text[:limit]
    digest = hashlib.sha256(raw_log.encode("utf-8")).hexdigest()
    footer = ARTIFACT_FOOTER.format(total=len(raw_log), artifact_id=digest)
    if "capture capped at" in raw_log:
        footer = footer.replace("characters total;", "characters total (capture capped);")
    return text[:limit] + "\n" + footer


def _failures_of(row: dict, output: str) -> list[dict]:
    """The failures in the output of a check that did not pass, equal ones once. `row`: what is known of the check."""
    found = parse_pytest(output) if row["parser"] == "pytest" else parse_generic(output)
    if row["timed_out"]:
        # A hung check's log tail is not a distinct failure; the full log stays in the artifact.
        found = [f for f in found if f["kind"] != "log"] or [
            {"kind": "timeout", "file": "", "line": None, "message": f"timed out after {row['timeout']}s"}]
    return _dedup(row["name"], found)


async def run_verify(checks: list, exec_cmd, summary_chars: int) -> ToolOutput:
    """Run every configured check serially. `exec_cmd(command, timeout)` gives (code, output), and where it can tell,
    whether the harness's limit ended the command; else an exit code of 124 says so. An output is read in a thread. A
    cancel doesn't wait for it: the thread ends by itself, and what it found is dropped."""
    if not checks:
        raise ToolError("no configured checks")
    logs: list[str] = []
    check_rows: list[dict] = []
    failures: list[dict] = []
    for check in checks:
        timeout = min(int(getattr(check, "timeout", 120) or 120), 1800)
        code, output, *known = await exec_cmd(check.command, timeout)
        timed_out = known[0] if known else code == 124
        logs.append(f"=== {check.name} (exit {code}) ===\n{output}")
        row = {"name": check.name, "code": code, "timed_out": timed_out, "timeout": timeout,
               "parser": infer_parser(check)}
        check_rows.append(row)
        if timed_out or code != 0:
            failures.extend(await asyncio.to_thread(_failures_of, row, output))
    raw_log = "\n\n".join(logs)
    ok = all(row["code"] == 0 and not row["timed_out"] for row in check_rows)
    payload = {"ok": ok, "checks": check_rows, "failures": failures}
    rendered = bound_rendered(render_verify(payload, summary_chars), summary_chars, raw_log)
    return ToolOutput(rendered, artifact_content=raw_log, extra={"verify": payload})
