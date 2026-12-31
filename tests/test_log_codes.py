"""The Server's log names no session and no CLI conversation: a short code computed from the id stands in its place."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from harness import cli_backends, cli_domains, fileops, log_codes, manager, projects, sandbox, storage
from harness.config import SandboxConfig
from harness.runner_contract import RunnerError
from test_cli_domains import _standard
from test_log_redaction import ask, daemon, lines_after, uvicorn_loggers  # noqa: F401 - fixtures
from waits import scaled

ROOT = Path(__file__).resolve().parent.parent
SID = "c0ffee1234"
CONVERSATION = "1f0c2d3e-4b5a-4c6d-8e7f-9a0b1c2d3e4f"


@pytest.fixture
def root_logger(monkeypatch):
    """The root logger as a new process has it: pytest's own handlers would keep the Server from adding its own."""
    root = logging.getLogger()
    level = root.level
    monkeypatch.setattr(root, "handlers", [])
    yield root
    root.setLevel(level)


@pytest.fixture
def server(root_logger, daemon):  # noqa: F811 - the fixture
    """`python -m harness` as its main() starts it: its Manager, and all that its log handlers write."""
    m, log = daemon
    own = [h for h in root_logger.handlers if type(h) is logging.StreamHandler]
    assert len(own) == 1
    own[0].setStream(log)
    return m, log


def new_session(m) -> str:
    return m.create("made-up prompt", project="scratch")["id"]


def lines_with(log, text: str) -> list[str]:
    return [line for line in log.getvalue().splitlines() if text in line]


# The lines that named a session or a conversation -----------------------------------------------------------------------
def test_the_access_log_names_no_session(server):
    m, log = server
    key, token = m.db.main.credentials.create_api_key("made-up", "sessions", "app")
    app = {"Authorization": f"Bearer {token}"}
    assert ask(m, "POST", "/api/v1/sessions", body='{"prompt": "x"}', **app, **{"Content-Type": "application/json"}) == 201
    (sid,) = m.db.app_session_ids(key["id"])
    m.db.for_session(sid).sessions.update_session(sid, status="cancelled")
    start = len(log.getvalue())
    asked = [("GET", f"/api/v1/sessions/{sid}", 200), ("DELETE", f"/api/v1/sessions/{sid}", 204),
             ("GET", f"/api/v1/sessions/{sid}", 404)]
    assert [ask(m, method, path, **app) for method, path, _ in asked] == [status for _, _, status in asked]
    written = lines_after(log, start, len(asked))
    assert sid not in written
    lines = re.findall(r'"(\S+) (/api/v1/sessions/)\S+ HTTP/1\.1" (\d+)', written)
    assert lines == [(method, "/api/v1/sessions/", str(status)) for method, _, status in asked]


def test_the_erase_of_a_cli_history_names_no_conversation(server, monkeypatch):
    _, log = server

    async def run_cmd(_command, **_kwargs):
        return 0, "3", ""
    monkeypatch.setattr(cli_domains, "run_cmd", run_cmd)
    asyncio.run(cli_domains.erase_history("claude", _standard("claude"), "app-a", CONVERSATION))
    (line,) = lines_with(log, "erased claude history")
    assert CONVERSATION not in line and "(3 items)" in line


def test_a_runner_that_refuses_to_discard_a_branch_names_no_session(server, monkeypatch):
    m, log = server
    sid = new_session(m)

    async def refuse(*_args, **_kwargs):
        raise RunnerError(f"fatal: 'agent/{sid}' is checked out", kind="git")
    monkeypatch.setattr(m.hub, "call", refuse)
    with pytest.raises(Exception, match="git"):
        asyncio.run(m.remote({**m.db.sessions.get_session(sid), "target": "mac"}, "discard", {"repo": ""}))
    (line,) = lines_with(log, "shown as")
    assert sid not in line and "discard of " in line and " on mac" in line


def _sandbox(tmp_path, monkeypatch, sid, answer):
    async def run_cmd(command, **_kwargs):
        return answer(command)
    monkeypatch.setattr(sandbox, "run_cmd", run_cmd)
    return sandbox.Sandbox(sid, tmp_path, SandboxConfig(), install="this-install")


def test_a_removal_that_is_not_confirmed_names_no_session(server, monkeypatch, tmp_path):
    _, log = server
    sid = uuid.uuid4().hex[:10]
    box = _sandbox(tmp_path, monkeypatch, sid, lambda _command: (1, "", f"no answer about harness-{sid}"))
    asyncio.run(box.remove())
    (line,) = lines_with(log, "removal not confirmed")
    assert sid not in line and "sandbox harness-" in line


def test_a_container_of_another_install_names_no_session(server, monkeypatch, tmp_path):
    _, log = server
    sid, cid = uuid.uuid4().hex[:10], "5" * 64
    found = json.dumps([{"Id": cid, "Config": {"Labels": {}}, "Mounts": []}])
    box = _sandbox(tmp_path, monkeypatch, sid, lambda command: (0, "" if command[1] == "ps" else found, ""))
    assert asyncio.run(box._left_behind()) == []
    (line,) = lines_with(log, "is not this install's")
    assert sid not in line and "sandbox harness-" in line and cid[:12] in line


def test_the_line_of_a_conversation_id_of_any_form_holds_its_code(server, monkeypatch):
    _, log = server
    other = "chat_Made-Up-0001"     # an id that the eraser takes and that has no form of its own

    async def run_cmd(_command, **_kwargs):
        return 0, "1", ""
    monkeypatch.setattr(cli_domains, "run_cmd", run_cmd)
    asyncio.run(cli_domains.erase_history("claude", _standard("claude"), "app-a", other))
    (line,) = lines_with(log, "erased claude history")
    assert other not in line and f"history {log_codes.code(other)} (1 items)" in line


# One code for an id, in every line and after a restart ------------------------------------------------------------------
def test_the_code_of_an_id_is_the_same_in_every_line_and_in_every_process(server):
    m, log = server
    sid = new_session(m)
    ask(m, "GET", f"/api/v1/sessions/{sid}", Authorization="Bearer made-up")
    logging.getLogger("harness.manager").warning("resuming session %s", sid)
    logging.getLogger("a.library").error("in agent/%s", sid)
    lines_after(log, 0, 1)
    assert len(lines_with(log, log_codes.code(sid))) == 3 and sid not in log.getvalue()
    # Written down, so that a change of the code, which cuts older lines off, is seen.
    assert log_codes.code("0123456789") == "id~nrkknikvmhqu"
    assert log_codes.code(CONVERSATION) == "id~qsktplqinvqv"


def test_two_sessions_have_different_codes():
    codes = {log_codes.code(f"{n:010x}") for n in range(20_000)}
    assert len(codes) == 20_000 and all(re.fullmatch("id~[g-v]{12}", c) for c in codes)


def test_the_command_prints_the_code_that_the_log_holds():
    done = subprocess.run([sys.executable, "-m", "harness.log_codes", SID, SID.upper(), CONVERSATION], cwd=ROOT,
                          capture_output=True, text=True, timeout=scaled(60))
    assert (done.returncode, done.stdout.split()) == (0, [log_codes.code(SID)] * 2 + [log_codes.code(CONVERSATION)])
    without = subprocess.run([sys.executable, "-m", "harness.log_codes"], cwd=ROOT, capture_output=True, text=True,
                             timeout=scaled(60))
    assert without.returncode == 1 and "usage" in without.stderr


def command(*arguments: str, names: list[str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "harness.log_codes", *arguments], cwd=ROOT, capture_output=True, text=True,
                          input=None if names is None else "".join(f"{name}\n" for name in names), timeout=scaled(60))


def test_the_command_prints_a_name_with_an_id_as_the_log_has_it():
    other, image = "chat_Made-Up-0001", "0a1b2c3d4e5f"       # neither has the form of an id in the server's own lines
    done = command(f"harness-{SID}-claude", f"agent/{SID}", other, image)
    code = log_codes.code(SID)
    assert done.stdout.split() == [f"harness-{code}-claude", f"agent/{code}", log_codes.code(other), log_codes.code(image)]
    done = command(code)
    assert (done.returncode, done.stdout) == (1, "") and "is a code already" in done.stderr


# From a line to the thing it names, while that is there ------------------------------------------------------------------
def lead_to(code: str, names: list[str]) -> list[str]:
    """Those of `names` that the command shows with `code`."""
    shown = [line.split("\t") for line in command("-", names=names).stdout.splitlines()]
    assert [name for _, name in shown] == names
    return [name for as_logged, name in shown if code in as_logged]


def test_a_line_leads_to_the_folder_that_stays_until_it_is_gone(server, monkeypatch):
    m, log = server
    key, token = m.db.main.credentials.create_api_key("made-up", "sessions", "app")
    app = {"Authorization": f"Bearer {token}"}
    for _ in range(2):
        assert ask(m, "POST", "/api/v1/sessions", body='{"prompt": "x"}', **app, **{"Content-Type": "application/json"}) == 201
    sid, other = m.db.app_session_ids(key["id"])
    root = storage.workspaces_dir(m.cfg, "owner", key["id"])
    for each in (sid, other):
        m.db.for_session(each).sessions.update_session(each, status="cancelled")
        (root / each).mkdir(parents=True, exist_ok=True)

    def stays(path):
        raise PermissionError(13, "Permission denied", str(path))
    with monkeypatch.context() as patch:
        patch.setattr(manager, "remove_tree", stays)
        assert ask(m, "DELETE", f"/api/v1/sessions/{sid}", **app) == 503
    (line,) = lines_with(log, "an erase is incomplete")
    assert sid not in line
    (code,) = set(re.findall("id~[g-v]{12}", line))
    folders = [path.name for path in sorted(root.iterdir())]
    assert lead_to(code, folders) == [sid] and other in folders
    assert ask(m, "DELETE", f"/api/v1/sessions/{sid}", **app) == 204
    assert lead_to(code, [path.name for path in sorted(root.iterdir())]) == []


def test_a_line_leads_to_the_folder_that_belongs_to_another_session(server):
    m, log = server
    sid, other = new_session(m), new_session(m)
    root = Path(m.cfg.workspaces_dir)
    (root / other).mkdir(parents=True, exist_ok=True)
    with pytest.raises(manager.EraseIncomplete):
        m._erase_unclear(m.db.sessions.get_session(sid), root / other, other)
    (line,) = lines_with(log, "belongs to session")
    code = re.search(r"belongs to session (\S+)\.", line)
    assert code and sid not in line and other not in line
    assert lead_to(code[1], [path.name for path in root.iterdir()]) == [other]


def test_a_line_leads_to_the_container_that_may_still_run(server):
    _, log = server
    end = cli_backends.container_end(f"harness-{SID}-claude")
    next(end)
    end.send((1, "", "permission denied"))
    end.send((1, "", "permission denied"))
    with pytest.raises(StopIteration):
        end.send((0, "running", ""))
    (line,) = lines_with(log, "could not remove CLI container")
    (code,) = re.findall("id~[g-v]{12}", line)
    names = ["harness-9f8e7d6c5b-claude", f"harness-{SID}-claude", "something-else"]
    assert SID not in line and lead_to(code, names) == names[1:2]


def test_names_that_differ_only_in_case_and_hidden_ones_are_all_shown():
    names = [SID, SID.upper(), f".clone-{SID}-x1y2z3", f"/made-up/apps/app-x/checkpoints/{SID}", " c0ffee9999"]
    assert lead_to(log_codes.code(SID), names) == names[:4]


def test_a_name_that_is_no_text_ends_no_list():
    done = subprocess.run([sys.executable, "-m", "harness.log_codes", "-"], cwd=ROOT, capture_output=True,
                          input=b"\xff\xfe\n" + SID.encode() + b"\n", timeout=scaled(60))
    assert done.returncode == 0 and done.stdout.splitlines()[1] == f"{log_codes.code(SID)}\t{SID}".encode(), done.stderr


# What is an id and what is none -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("id_", [SID, "0123456789", "abcdefabcd", CONVERSATION, "ses_f5f0271e7ffeMadeUp00000000"])
@pytest.mark.parametrize("line", [
    "{}", "session {} crashed", "session-{}", "harness-{}-cursor", "agent/{}", "/data/workspaces/{}/a.txt", "{}.md",
    ".clone-{}-x1", "'{}'", r"D:\workspaces\{}\a", r"D:\\workspaces\\{}", r"said\n{}\nand", r"said\x00{}", r"\x1b{}",
    r"\u0000{}", r"said\b{}", "/s%2F{}%2Fevents", "/s%252f{}", "?q=%{}", "?a={}&b=1", "100%{}", "{0} and {0}",
])
def test_an_id_becomes_its_code_wherever_it_stands(id_, line):
    for spelled in (id_, id_.upper()):
        for from_client in (False, True):
            assert log_codes.coded(line.format(spelled), from_client=from_client) == line.format(log_codes.code(id_))


@pytest.mark.parametrize("id_", [SID, CONVERSATION, "ses_f5f0271e7ffeMadeUp00000000"])
def test_an_id_with_encoded_characters_becomes_its_code(id_):
    every = "".join(f"%{ord(c):02x}" for c in id_)
    for spelled in (every, every.upper(), every.replace("%", "%25"), every.replace("%", "%2525"), every[:3] + id_[1:],
                    id_[:-1] + every[-3:], "".join(f"\\x{ord(c):02x}" for c in id_),
                    "".join(f"\\u{ord(c):04x}" for c in id_)):
        line = log_codes.coded(f"/api/v1/sessions/{spelled}?after=1", from_client=True)
        assert line == f"/api/v1/sessions/{log_codes.code(id_)}?after=1"


@pytest.mark.parametrize("text", [
    "", "started in /srv/a", "container 0123456789ab", "sandbox harness-x-0123456789ab", "harness-erase-0123456789abcdef", "op 0123456789abcdef0123456789abcdef",
    "commit " + "0a" * 20, "sha256:" + "0a" * 32, "h-" + "0a" * 12, "k-0123abcd", "2026-12-31 04:30:12,345", "deadbeef",
    "123456789", "call_1767139200123_0", "at 0x7f12345678ab", "100% of it", r"C:\abc\x", "ses_short", "id~", "id~short",
    "processes_of_the_server",
])
def test_what_is_no_id_stays_as_it_is(text):
    assert log_codes.coded(text) == text


def test_digits_beside_an_id_do_not_keep_it_in_a_line_of_a_client(server):
    m, log = server
    beside = [f"{SID}0", f"a{SID}", f"00{SID}", f"{SID}{SID}", SID + "0" * 30, f"%61{SID}", f"a{CONVERSATION}", f"{CONVERSATION}a",
              f"ses_{SID}%30123ses_0123{'g' * 20}"]
    for spelled in beside:
        ask(m, "GET", f"/api/v1/sessions/{spelled}?after={spelled}")
    written = lines_after(log, 0, len(beside))
    assert written.count('"GET /api/v1/sessions/') == len(beside)
    assert SID not in written and CONVERSATION not in written


def test_a_number_among_the_arguments_is_no_id(server):
    _, log = server
    logging.getLogger("harness.backup").info("backup of %s (%d bytes) at %s", SID, 1234567890, 1767139200.5)
    (line,) = lines_with(log, "backup of")
    assert line.endswith(f"backup of {log_codes.code(SID)} (1234567890 bytes) at 1767139200.5")


# What a client can't do -------------------------------------------------------------------------------------------------
def test_a_client_puts_no_code_and_no_line_of_its_own_in_the_log(server):
    m, log = server
    forged = log_codes.code(SID)
    paths = [f"/api/v1/sessions/{forged}", f"/api/v1/sessions/x?a={forged}&b={forged}x", f"/{forged[:-1]}{forged}",
             f"/id~{forged}", f"/a%0AINFO:%20{forged}", f"/a%0D%0A{forged}", f"/x{forged[:9]}{SID}{forged[9:]}"]
    for path in paths:
        ask(m, "GET", path)
    written = lines_after(log, 0, len(paths)).splitlines()
    asked = [line for line in written if "HTTP/1.1" in line]
    assert len(asked) == len(paths) and all(line.startswith("INFO:     127.0.0.1:") for line in asked)
    # The last one named the id itself, and has its code for that.
    assert [forged in line for line in asked] == [False] * (len(paths) - 1) + [True]


# Every line passes the one place ----------------------------------------------------------------------------------------
def test_error_traces_and_lines_of_libraries_hold_the_code(server):
    _, log = server
    try:
        try:
            raise KeyError(SID)
        except KeyError as e:
            raise RuntimeError(f"no folder /data/{SID}") from e
    except RuntimeError:
        logging.getLogger("harness.runner").exception("session %s crashed", SID)
        logging.getLogger("uvicorn.error").exception("Exception in ASGI application")
    logging.getLogger("httpx").info('HTTP Request: GET http://127.0.0.1:1/%s "HTTP/1.1 200 OK"', SID)
    written = log.getvalue()
    assert SID not in written and written.count(log_codes.code(SID)) == 6
    assert written.count("Traceback (most recent call last)") == 4


THE_SERVER = """
import gc, logging, sys, threading, types, warnings
import uvicorn
from harness import __main__ as daemon, log_codes

SID = sys.argv.pop()

class Broken:
    def __del__(self):
        raise ValueError(f"not raised {SID}")

def fail():
    raise ValueError(f"in a thread {SID}")

def run(app, **options):
    uvicorn.Config(app, **options)
    loggers = [logging.getLogger(), *(x for x in logging.root.manager.loggerDict.values() if isinstance(x, logging.Logger))]
    handlers = [h for x in loggers for h in x.handlers if not isinstance(h, logging.NullHandler)]
    assert len(handlers) == 3 and all(isinstance(h.formatter, log_codes.Coded) for h in handlers), handlers
    thread = threading.Thread(target=fail, name=f"stop-{SID}")
    thread.start()
    thread.join()
    Broken()
    gc.collect()
    warnings.warn(f"a warning {SID}")
    logging.getLogger("harness").warning("%d", f"no number {SID}")
    raise ValueError(f"at the end {SID}")

daemon.config_mod.load = lambda *_: types.SimpleNamespace(host="127.0.0.1", port=0)
daemon.Manager = daemon.create_app = lambda x: x
daemon.uvicorn = types.SimpleNamespace(run=run)
daemon.main()
"""


def test_what_python_itself_writes_goes_through_the_log():
    done = subprocess.run([sys.executable, "-c", THE_SERVER, SID], cwd=ROOT, capture_output=True, text=True,
                          timeout=scaled(60))
    assert done.returncode == 1 and SID not in done.stdout + done.stderr, done.stderr
    for said in ("in a thread", "not raised", "a warning", "at the end"):
        assert f"{said} {log_codes.code(SID)}" in done.stderr, done.stderr
    assert "WARNING harness: a line could not be made of '%d': TypeError" in done.stderr


def test_a_long_line_takes_no_long_time():
    size = 1 << 20
    for piece in ("0123456789-", "0123456789abcdef", "%61", "%25", "01234567-0123-", "ses_", "id~ghijkl", "\\x00", "a word "):
        started = time.perf_counter()
        log_codes.coded(piece * (size // len(piece)), from_client=True)
        assert time.perf_counter() - started < scaled(20), piece    # under a second here; the square of it would be hours


def written(logger: str, message: str, *args, **extra) -> str:
    """The line of a record, as each of the Server's handlers makes it."""
    record = logging.LogRecord(logger, logging.WARNING, "", 0, message, args, None)
    vars(record).update(extra)
    return log_codes.Coded(logging.Formatter("%(levelname)s: %(message)s")).format(record)


SPELLED = [SID, CONVERSATION, "".join(f"%{'25' * 12}{ord(c):x}" for c in SID), "".join(f"\\x{ord(c):x}" for c in SID)]


@pytest.mark.parametrize("spelled", SPELLED, ids=["an id", "a conversation", "encoded", "escaped"])
@pytest.mark.parametrize("edge", ["first", "last"])
def test_the_line_of_a_long_address_is_cut_beside_an_id(spelled, edge):
    code = re.escape(log_codes.code(spelled))
    for beside in range(0, 2600, 1 if len(spelled) < 50 else 5):
        dots = "." * beside + spelled + "." * 9000 if edge == "first" else "." * 9000 + spelled + "." * beside
        for line in (written("uvicorn.access", '%s - "%s %s HTTP/%s" %d', "192.0.2.1:5", "GET", f"/x?a={dots}", "1.1", 401),
                     written("harness", "refused %s %s from %s (%s)", "GET", f"/x?a={dots}", "a@b.c", "why", **log_codes.holds(client_text=True))):
            assert len(line) < 3000
            assert re.fullmatch(rf'WARNING: (?:192\.0\.2\.1:5 - "|refused )GET /x\?a=\.*(?:{code}\.*)?\u2026\.*(?:{code}\.*)?'
                                r'(?: HTTP/1\.1" 401| from a@b\.c \(why\))', line), (beside, line)


def test_a_long_address_of_one_word_leaves_the_route_and_the_status(server):
    m, log = server
    assert ask(m, "GET", "/api/v1/sessions/" + "%30123456789-" * 4500) == 401
    lines_after(log, 0, 1)
    (line,) = lines_with(log, "HTTP/1.1")
    assert re.search(r'"GET /api/v1/sessions/\u2026 HTTP/1\.1" 401', line)


# A text that is cut -----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("id_", [SID, CONVERSATION, f"harness-{SID}-0123456789ab"])
def test_a_cut_leaves_no_part_of_an_id(id_):
    text = f"said about {id_}: no"
    for most in range(len(text) + 2):
        for cut, whole in ((fileops.first_part(text, most), text[:most]), (fileops.last_part(text, most), text[-most:] if most else "")):
            assert whole.startswith(cut) or whole.endswith(cut)
            words = [w for w in re.split(r"[^\w%-]+", cut) if w]
            assert set(words) <= {"said", "about", id_, "no"}, (most, cut)
    assert fileops.first_part("a b" + "c" * 500, 100) == "a b" + "c" * 97     # no id is so long: cut as before
    assert fileops.last_part("c" * 500, 100) == "c" * 100


def test_the_lines_of_cut_texts_hold_no_part_of_a_session_id(server, monkeypatch, tmp_path):
    _, log = server
    sid = "9c0ffee129"
    for at in range(1, 10):     # the cut of 300 characters, and the one that begins the end of a git text, in each place
        box = _sandbox(tmp_path, monkeypatch, sid, lambda _command, at=at: (1, "", "." * (300 - at) + sid + " is there"))
        asyncio.run(box.remove())
        projects.tell("made up", projects.GitError("x" * 200 + " " + sid + "." * (2 * projects._SHOWN_MOST - at)))
    written = log.getvalue()
    lines = lines_with(log, "removal not confirmed") + lines_with(log, "shown as")
    assert len(lines) == 18 and sid not in written
    parts = {sid[:n] for n in range(3, 10)} | {sid[n:] for n in range(1, 8)}
    assert not [line for line in lines if any(part in line for part in parts)]


def test_the_error_about_a_networks_options_holds_no_part_of_an_id(server):
    _, log = server
    for at in range(1, 10):
        logging.getLogger("harness").warning("%s", sandbox.network_option_error("made-up", "." * (300 - at) + "9c0ffee129 is there"))
    lines = lines_with(log, "could not create sandbox network")
    assert [line.partition("newer): ")[2] for line in lines] == ["." * (300 - at) for at in range(1, 10)]
