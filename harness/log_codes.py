"""Puts a short code in place of each session id and CLI conversation id in the Server's log.

    python -m harness.log_codes ID    prints the code of an id, or a name with an id in it as the log has it
    python -m harness.log_codes -     reads names, one on a line, and prints each as the log has it, a tab, and the name

The code is computed from the id alone, so it is the same in every line and after a restart, and nothing is stored that
leads from a code to an id. Whoever has the id can compute its code (docs/production-signals.md, "Find a session's lines").
A folder or container that is still there is found by the second command ("From a line to the folder or container").

Every line gets it at one place, the formatter of each log handler (`Coded`), once the line is whole: the message, a
traceback, a library's line and uvicorn's access line alike. What counts as an id is decided by its form, since an erased
session's id is known nowhere any more:

- a session id is 10 hex digits (`Manager.create`). Longer runs of hex digits with a usual length (`_OTHER_LENGTHS`) are
  other things that the log has to name, such as a container, a commit or an audited operation, and stay. In a line with
  text that a client sent, each run of 10 or more becomes a code, so digits put next to an id don't keep it in the log;
- a CLI conversation id is a UUID, or `ses_` and letters and digits. The line that may hold one of another form names it
  in `extra=holds(...)`.

Upper case and percent-encoded or backslash-escaped characters are read as what they stand for. Text that already looks
like a code is changed, so a code in the log was always put there by this module.
"""

from __future__ import annotations

import copy
import hashlib
import io
import logging
import logging.config
import re
import string
import sys
import threading
import warnings
from bisect import bisect_right
from contextlib import contextmanager
from typing import Any, Iterator

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
PREFIX = "id~"
NOT_A_CODE = "id~?"         # in place of text that looks like a code but was in the line before
_LETTERS = str.maketrans("0123456789abcdef", "ghijklmnopqrstuv")    # no hex digits, so a code never looks like an id
_CODE_LENGTH = 12           # 48 bits: among 100,000 ids, two with the same code are as likely as 1 in 50,000
_SESSION_LENGTH = 10
_OTHER_LENGTHS = frozenset({12, 16, 24, 32, 40, 64})

_UUID = "[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
# What its form alone tells from other text, and hex digits, which are looked for on their own: an id can be part of both
_WHOLE = re.compile(f"(?P<code>{PREFIX}[g-v]{{{_CODE_LENGTH}}})|{_UUID}|ses_[0-9a-z]{{16,}}", re.IGNORECASE)
_DIGITS = re.compile(f"[0-9a-f]{{{_SESSION_LENGTH},}}", re.IGNORECASE)
# %61, also encoded again as %2561, and what repr() and JSON write for a character that they don't show as it is
_ESCAPE = re.compile(r"%(?:25)*([0-9a-f]{2})|\\x([0-9a-f]{2})|\\u([0-9a-f]{4})|\\[abf]", re.IGNORECASE)


def code(id_: str) -> str:
    """The code that stands in the log in place of `id_`, however that is spelled."""
    plain = _ESCAPE.sub(_unescaped, id_.strip()).lower()
    digest = hashlib.sha256(b"agent-harness log code\n" + plain.encode("utf-8", "surrogatepass")).hexdigest()
    return PREFIX + digest[:_CODE_LENGTH].translate(_LETTERS)


def coded(text: str, *, from_client: bool = False, numbers: frozenset[str] = frozenset(), held: tuple[str, ...] = ()) -> str:
    """`text` with a code in place of each id. Only for a text that has none yet: a code in it would be taken for one that
    somebody else put there. `from_client`: it holds text that a client sent. `numbers`: what is known to be a number.
    `held`: ids of any form that are in it."""
    spans: list[tuple[int, int, str]] = []
    for id_ in held:
        spans += [(m.start(), m.end(), code(id_)) for m in re.finditer(re.escape(id_), text)]
    whole, digits = _whole(text), _digits(text, from_client, numbers)
    if "%" in text or "\\" in text:
        plain, place = _plain(text)
        whole = [(place(start), place(end), put) for start, end, put in _whole(plain)] + whole
        digits = [(place(start), place(end), put) for start, end, put in _digits(plain, from_client, numbers)] + digits
    # Of the first kind the longest one counts. Among digits, those read without the escapes: the digits of an escape can
    # look like the start of an id. The text as it stands comes last, for an id after a plain "%".
    spans += sorted(whole, key=lambda span: span[0] - span[1]) + digits
    out, at = [], 0
    for start, end, put in _apart(spans):
        out += [text[at:start], put]
        at = end
    return "".join([*out, text[at:]])


def _apart(spans: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    """In the order of the text, those that overlap none given before them."""
    if len(spans) < 2:
        return spans
    kept: list[tuple[int, int, str]] = []
    starts: list[int] = []
    for span in spans:
        at = bisect_right(starts, span[0])
        if (at == 0 or kept[at - 1][1] <= span[0]) and (at == len(kept) or span[1] <= kept[at][0]):
            kept.insert(at, span)
            starts.insert(at, span[0])
    return kept


def _whole(text: str) -> list[tuple[int, int, str]]:
    return [(m.start(), m.end(), NOT_A_CODE if m["code"] else code(m[0])) for m in _WHOLE.finditer(text)]


def _digits(text: str, from_client: bool, numbers: frozenset[str]) -> list[tuple[int, int, str]]:
    return [(m.start(), m.end(), code(m[0])) for m in _DIGITS.finditer(text) if _is_id(m[0], from_client, numbers)]


def _is_id(run: str, from_client: bool, numbers: frozenset[str]) -> bool:
    if len(run) == _SESSION_LENGTH:
        return run not in numbers
    return from_client or not (len(run) in _OTHER_LENGTHS or run.isdecimal())


def _unescaped(escape: re.Match) -> str:
    digits = escape[1] or escape[2] or escape[3]
    return chr(int(digits, 16)) if digits else " "


def _plain(text: str):
    """`text` with one character for each escape, and what finds the place in `text` of a place in it."""
    parts, starts, shifts, at, length = [], [0], [0], 0, 0
    for m in _ESCAPE.finditer(text):
        parts += [text[at:m.start()], _unescaped(m)]
        length += m.start() - at + 1
        at = m.end()
        starts.append(length)
        shifts.append(at - length)
    parts.append(text[at:])
    return "".join(parts), lambda place: place + shifts[bisect_right(starts, place) - 1]


# The set-up of the log --------------------------------------------------------------------------------------------------
_FROM_CLIENT, _HELD = "holds_client_text", "held_ids"
_FIRST, _LAST = 2000, 500       # characters that a long line with text of a client keeps: the method and route, the status
_OF_AN_ID = string.ascii_letters + string.digits + "_-%\\"       # with what an escape is written with


def holds(*ids: str, client_text: bool = False) -> dict[str, Any]:
    """`extra` for a line that holds `ids` of any form, or text that a client sent."""
    return {_HELD: tuple(filter(None, ids)), _FROM_CLIENT: client_text}


class Coded(logging.Formatter):
    """What `inner` makes of a record, with codes in place of the ids."""

    def __init__(self, inner: logging.Formatter):
        super().__init__()
        self.inner = inner

    def format(self, record: logging.LogRecord) -> str:
        """The finished line. A long one with text of a client loses its middle first: the rule takes time with the length,
        and requests would wait for it."""
        try:
            text = self.inner.format(record)
        except Exception as e:  # noqa: BLE001 - logging would print the arguments as they are
            text = f"{record.levelname} {record.name}: a line could not be made of {record.msg!r}: {type(e).__name__}"
        # uvicorn's lines hold the address that a client asked for. Its tracebacks name files of the installation.
        from_client = getattr(record, _FROM_CLIENT, False) or (record.name.startswith("uvicorn") and not record.exc_info)
        if from_client and len(text) > _FIRST + _LAST:
            # Nothing of an id may stay at the cut, however it is spelled, so all goes that could be part of one.
            text = f"{text[:_FIRST].rstrip(_OF_AN_ID)}\u2026{text[-_LAST:].lstrip(_OF_AN_ID)}"
        return coded(text, from_client=from_client, numbers=_numbers(record.args), held=getattr(record, _HELD, ()))


def _numbers(args: object) -> frozenset[str]:
    """The digits of the numbers among a record's arguments: a size of 10 digits is no id."""
    numbers = [str(a).lstrip("-") for a in args if type(a) in (int, float)] if isinstance(args, tuple) else []
    return frozenset(part for number in numbers for part in number.split("."))


def set_up() -> None:
    """The root logger's handler, as `logging.basicConfig` makes it: nothing, when there is a handler already."""
    handler = logging.StreamHandler()
    handler.setFormatter(Coded(logging.Formatter(FORMAT)))
    logging.basicConfig(level=logging.INFO, handlers=[handler])


def uvicorn_config() -> dict[str, Any]:
    """uvicorn's own `log_config`, with codes in the lines of its handlers."""
    from uvicorn.config import LOGGING_CONFIG
    config = copy.deepcopy(LOGGING_CONFIG)
    config["formatters"] = {name: {"()": _coded_formatter, "inner": inner} for name, inner in config["formatters"].items()}
    return config


def _coded_formatter(inner: dict[str, Any]) -> Coded:
    return Coded(logging.config.DictConfigurator({"version": 1}).configure_formatter(dict(inner)))


@contextmanager
def all_output() -> Iterator[None]:
    """While it lasts, what Python itself would write to stderr goes through the log: an error that ends the program or a
    thread, one that nobody can catch, and a warning."""
    log = logging.getLogger("harness")

    def in_thread(args) -> None:
        if args.exc_type is not SystemExit:
            log.error("the thread %s ended with an error", args.thread.name if args.thread else "?",
                      exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    def not_raised(args) -> None:
        log.error("%s: %r", args.err_msg or "an error could not be raised", args.object,
                  exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    def warned(message, category, filename, lineno, file=None, line=None) -> None:
        log.warning("%s", warnings.formatwarning(message, category, filename, lineno, line).strip())

    before = threading.excepthook, sys.unraisablehook, warnings.showwarning, logging.raiseExceptions
    threading.excepthook, sys.unraisablehook, warnings.showwarning = in_thread, not_raised, warned
    logging.raiseExceptions = False     # else a handler that can't write a record prints its arguments as they are
    try:
        yield
    except Exception:  # noqa: BLE001 - Python would print it
        log.critical("the Server ended with an error", exc_info=True)
        raise SystemExit(1) from None
    finally:
        threading.excepthook, sys.unraisablehook, warnings.showwarning, logging.raiseExceptions = before


def main() -> None:
    if sys.argv[1:] == ["-"]:
        for stream, errors in (sys.stdin, "surrogateescape"), (sys.stdout, "backslashreplace"):
            if isinstance(stream, io.TextIOWrapper):
                stream.reconfigure(errors=errors)   # a name can be no text; the log has it as `storage.readable` writes it
        for line in sys.stdin:
            name = line.rstrip("\n")
            print(coded(name), name, sep="\t")
        return
    if len(sys.argv) < 2 or any(a.startswith("-") for a in sys.argv[1:]):
        raise SystemExit("usage: python -m harness.log_codes ID [ID ...], or - to read names, one on a line")
    print("\n".join(map(_as_logged, sys.argv[1:])))


def _as_logged(name: str) -> str:
    """An id's code, or `name` with the code of the id in it. What has no id's form is taken for an id all the same: the
    conversation id of a CLI can be of any form, and in the web server's lines more is taken for one."""
    shown = coded(name)
    if NOT_A_CODE in shown:
        raise SystemExit(f"{name} is a code already, or has one in it")
    return code(name) if shown == name else shown


if __name__ == "__main__":
    main()
