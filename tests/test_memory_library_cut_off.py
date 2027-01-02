"""A memory save, a refresh or a first copy that is cut off (#1413): by a cancel, or by a Server that ends with no
cleanup. Real git on made-up libraries in temporary folders."""
import asyncio
import contextlib
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from harness.fileops import CappedStream
from harness.llm import Completion
from harness.manager import Manager
from harness_modules.memory_library import service
from test_daemon import Script, call, make_cfg, needs_pinned_dirs, wait_status
from test_module_memory_library import PROFILE, _git_out, _left_commit, _library, _on_git, _push_upstream, _ready

ROOT = Path(__file__).resolve().parents[1]
REL = PROFILE[0]
SECOND = (REL, "# Second\n", "another")
OWN = "categories/projects/a.md"
MOMENTS = [(command, side) for command in ("fetch", "add", "commit", "push", "notes") for side in ("before", "after")]


LOCK_WAIT = getattr(service, "LOCK_WAIT", None)  # as the module has it


@pytest.fixture(autouse=True)
def _short_wait(monkeypatch):
    """The ten seconds that a lock file has to stay are only waited in the test about them."""
    monkeypatch.setattr(service, "LOCK_WAIT", 1.0, raising=False)


def _named(args):
    """The git command of a command line, behind `-C <folder>` and `-c <setting>`."""
    words = args[3:] if args[1] == "-C" else args[1:]
    while words[0] == "-c":
        words = words[2:]
    return words[0]


def _approvals(lib):
    """Every call is approved, with the card and the binding that `_propose` keeps for its call id."""
    rows = {}
    lib.cfg.categories = ["projects"]
    lib.db = SimpleNamespace(rows=rows, sessions=SimpleNamespace(
        approval_for_exact_call=lambda _sid, call_id, _names, _args: rows.get(call_id)))
    return rows


async def _propose(lib, call_id, text):
    args = {"path": REL, "content": text, "summary": call_id}
    detail, _, binding = await lib.preview_bound("memory_write", args)
    lib.db.rows[call_id] = {"status": "approved", "detail": detail, "binding": binding}
    return args


async def _approved(lib, call_id, text):
    args = await _propose(lib, call_id, text)
    return await lib.call("memory_write", args, session={"id": "s1"}, call_id=call_id)


async def _owner(lib, call_id, text):
    return await lib.owner_write(REL, text, call_id)


SAVES = [pytest.param(_owner, id="owner_write"), pytest.param(_approved, id="apply", marks=needs_pinned_dirs)]


def _hold(patch, command, side="before"):
    """The library's first `command` from now on never ends: it is held before git starts, or when git is done."""
    real, reached = service.run_cmd, asyncio.Event()

    async def run_cmd(args, **kwargs):
        if _named(args) != command or reached.is_set():
            return await real(args, **kwargs)
        if side == "after":
            await real(args, **kwargs)
        reached.set()
        await asyncio.Event().wait()

    patch.setattr(service, "run_cmd", run_cmd)
    return reached


async def _cancelled(work, reached):
    """Cancels `work` once `reached` is set; the cancel has to end it soon."""
    task = asyncio.create_task(work)
    waiting = asyncio.create_task(reached.wait())
    await asyncio.wait({task, waiting}, timeout=20, return_when=asyncio.FIRST_COMPLETED)
    waiting.cancel()
    assert reached.is_set(), task.done() and task.exception()
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=15)
    assert done and task.cancelled()


def _saved(lib, text, rel=REL):
    """The folder and the remote both hold `text`, and nothing is left over."""
    assert (lib.root / rel).read_text() == text
    assert _git_out(lib.root, "-C", lib.cfg.repo, "show", f"main:{rel}") == text.strip()
    assert _git_out(lib.root, "status", "--porcelain") == ""
    assert _git_out(lib.root, "rev-parse", "HEAD") == _git_out(lib.root, "-C", lib.cfg.repo, "rev-parse", "main")
    assert not list((lib.root / ".git").rglob("*.lock"))


def _error(work):
    with pytest.raises(service.ToolError) as e:
        asyncio.run(work)
    return str(e.value)


# A Server of its own that ends at one moment of one piece of work, without any cleanup; "-" is no moment.
SERVER = '''
import asyncio, os, sys
from types import SimpleNamespace
from harness.config import MemoryLibraryConfig
from harness_modules.memory_library import service

clone, repo, work, moment, side = sys.argv[1:6]
cfg = MemoryLibraryConfig(enabled=True, writes=True, repo=repo, clone_dir=clone, profile_path="profile.md",
                          categories=["projects"])
card = {}
lib = service.MemoryLibrary(cfg, db=SimpleNamespace(
    sessions=SimpleNamespace(approval_for_exact_call=lambda *_: card)))


real = service.run_cmd
async def run_cmd(args, **kwargs):
    words = args[3:] if args[1] == "-C" else args[1:]
    while words[0] == "-c":
        words = words[2:]
    if words[0] != moment:
        return await real(args, **kwargs)
    if side == "after":
        await real(args, **kwargs)
    os._exit(9)
service.run_cmd = run_cmd


async def main():
    if work == "refresh":
        return await lib.refresh(force=True)
    if work == "owner_write":
        return await lib.owner_write("profile.md", "# First\\n", "first")
    args = {"path": "profile.md", "content": "# First\\n", "summary": "first"}
    detail, _, binding = await lib.preview_bound("memory_write", args)
    card.update(status="approved", detail=detail, binding=binding)
    await lib.call("memory_write", args, session={"id": "s1"}, call_id="c1")

asyncio.run(main())
'''


def _ended(lib, moment, side="before", work="owner_write"):
    """A Server that ended hard at `moment`. Returns the library as the next one has it."""
    done = subprocess.run([sys.executable, "-c", SERVER, str(lib.root), lib.cfg.repo, work, moment, side],
                          cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert done.returncode == 9, done.stderr
    return service.MemoryLibrary(lib.cfg, lib.db)


# ------------------------------------------------------------------------------------------------------- a save, cut off

@pytest.mark.parametrize("restarted", [False, True], ids=["same Server", "restarted"])
@pytest.mark.parametrize("command, side", MOMENTS)
@pytest.mark.parametrize("save", SAVES)
def test_the_save_after_a_cancelled_one_succeeds(tmp_path, monkeypatch, save, command, side, restarted):
    lib, _, _ = _ready(tmp_path)
    _approvals(lib)

    async def check():
        again = lib
        with monkeypatch.context() as patch:
            await _cancelled(save(lib, "first", "# First\n"), _hold(patch, command, side))
        if restarted:
            again = service.MemoryLibrary(lib.cfg, lib.db)
        await save(again, "second", "# Second\n")
    asyncio.run(check())
    _saved(lib, "# Second\n")


@pytest.mark.parametrize("moment, side", [*MOMENTS, ("merge", "before"), ("merge", "after")])
@pytest.mark.parametrize("save", SAVES)
def test_the_save_after_a_server_that_ended_hard_succeeds(tmp_path, save, moment, side):
    lib, _, _ = _ready(tmp_path)
    _approvals(lib)
    again = _ended(lib, moment, side, "owner_write" if save is _owner else "apply")
    asyncio.run(save(again, "second", "# Second\n"))
    _saved(lib, "# Second\n")


@pytest.mark.parametrize("moment, side", [*MOMENTS, ("merge", "before"), ("merge", "after")])
def test_the_refresh_after_a_server_that_ended_hard_succeeds(tmp_path, moment, side):
    """With the remote moved on. What was pushed is in the folder then, and nothing of what wasn't."""
    lib, seed, _ = _ready(tmp_path)
    again = _ended(lib, moment, side)
    pushed = moment in ("notes", "merge") or (moment, side) == ("push", "after")
    if pushed:
        _git_out(seed, "-c", "user.name=t", "-c", "user.email=t@t", "pull", "-q", "--rebase")
    _push_upstream(seed)
    asyncio.run(again.refresh())
    assert again.refresh_state == "ok" and not again.refresh_error
    assert (lib.root / "categories/projects/b.md").is_file()
    if pushed:
        _saved(lib, "# First\n")
    else:
        assert not (lib.root / REL).exists() and _git_out(lib.root, "status", "--porcelain") == ""


@pytest.mark.parametrize("how", ["cancelled", "ended"])
@pytest.mark.parametrize("command", ["add", "commit", "push"])
def test_a_save_that_was_not_pushed_leaves_the_folder_as_it_was(tmp_path, monkeypatch, command, how):
    """Before anybody settles anything. A card from before the cut still holds."""
    lib, _, _ = _ready(tmp_path)
    asyncio.run(lib.owner_write(REL, "# Before\n", "before"))
    if how == "ended":
        _ended(lib, command)
    else:
        async def cut():
            with monkeypatch.context() as patch:
                await _cancelled(lib.owner_write(REL, "# First\n", "first"), _hold(patch, command))
        asyncio.run(cut())
    _saved(lib, "# Before\n")
    assert _git_out(lib.root, "for-each-ref", "refs/heads", "--format=%(refname)") == "refs/heads/main"


def test_a_save_that_is_cut_off_again_and_again_does_no_harm(tmp_path, monkeypatch):
    lib, _, _ = _ready(tmp_path)
    again = _ended(lib, "commit")

    async def cut(command):
        await _cancelled(again.owner_write(REL, "# Cancelled\n", "cancelled"), _hold(patch, command))
    for command in ("fetch", "commit", "push", "status"):
        with monkeypatch.context() as patch:
            asyncio.run(cut(command))
    asyncio.run(again.owner_write(*SECOND))
    _saved(lib, "# Second\n")
    assert not [p.name for p in (lib.root / ".git").iterdir() if p.name.startswith("agent-harness")]


@needs_pinned_dirs
def test_a_cancelled_session_ends_and_the_next_session_can_save(tmp_path, monkeypatch):
    lib, _, _ = _ready(tmp_path)
    cfg = make_cfg(tmp_path)
    cfg.memory_library = lib.cfg
    lib.cfg.enabled, lib.cfg.categories = True, ["projects"]
    save = Completion(tool_calls=[call("memory_write", 0, path=REL, content="# First\n", summary="a note")])

    async def check():
        m = Manager(cfg, chat=Script([save, Completion(content="Saved.")]))
        await m.start(maintenance=False)
        await m.memory_library.refresh(force=True)
        with monkeypatch.context() as patch:
            reached = _hold(patch, "commit")
            first = m.create("remember this")
            await wait_status(m, first["id"], "waiting_approval")
            m.decide(first["id"], None, approve=True)
            await asyncio.wait_for(reached.wait(), 20)
            await asyncio.wait_for(m.cancel(first["id"]), 15)
            await wait_status(m, first["id"], "cancelled")
        second = m.create("remember that")
        await wait_status(m, second["id"], "waiting_approval")
        m.decide(second["id"], None, approve=True)
        await wait_status(m, second["id"], "done", timeout=30)
        await m.stop()
    asyncio.run(check())
    _saved(lib, "# First\n")


# -------------------------------------------------------------------------------- what a save does besides, as git does it

def _on_commit(root, name, body, folder=".git/hooks"):
    hook = root / folder / name
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\n" + body + "\n", newline="\n")
    hook.chmod(0o755)


@pytest.mark.parametrize("folder", [".git/hooks", ".githooks"], ids=["hooks", "core.hooksPath"])
def test_the_hooks_of_the_clone_run_for_a_save(tmp_path, folder):
    """They see the branch, the change and the other files, and can change or refuse the commit."""
    lib, _, note = _ready(tmp_path)
    log = (tmp_path / "log").as_posix()
    if folder != ".git/hooks":
        _git_out(lib.root, "config", "core.hooksPath", folder)
        (lib.root / ".git" / "info").mkdir(exist_ok=True)
        (lib.root / ".git" / "info" / "exclude").write_text(f"{folder}\n", newline="\n")
    _on_commit(lib.root, "pre-commit", f'echo "$(git symbolic-ref --short HEAD) $(git diff --cached --name-only) '
                                       f'$(cat {OWN})" >> "{log}"\n! grep -q Refused {REL}', folder)
    _on_commit(lib.root, "commit-msg", 'echo "Checked-by: hook" >> "$1"', folder)
    _on_commit(lib.root, "pre-push", f'echo pushed >> "{log}"', folder)
    asyncio.run(lib.owner_write(*SECOND))
    _saved(lib, "# Second\n")
    assert Path(log).read_text() == f"main {REL} # A\npushed\n"
    assert "Checked-by: hook" in _git_out(lib.root, "log", "-1", "--format=%B")
    assert "git commit failed" in _error(lib.owner_write(REL, "# Refused\n", "refused"))
    _saved(lib, "# Second\n")


def test_a_save_is_signed_and_has_the_author_that_the_clone_sets(tmp_path, monkeypatch):
    lib, _, _ = _ready(tmp_path)
    for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL"):
        monkeypatch.delenv(name, raising=False)
    signer = tmp_path / "signer"
    signer.write_text('#!/bin/sh\ncat >/dev/null\necho "[GNUPG:] SIG_CREATED " >&2\necho "made-up signature"\n',
                      newline="\n")
    signer.chmod(0o755)
    for name, value in (("gpg.program", signer.as_posix()), ("commit.gpgSign", "true"), ("user.name", "The Owner"),
                        ("user.email", "t@t")):
        _git_out(lib.root, "config", name, value)
    asyncio.run(lib.owner_write(*SECOND))
    commit = _git_out(lib.root, "cat-file", "commit", "HEAD")
    assert "made-up signature" in commit and "author The Owner <t@t>" in commit
    assert commit.endswith("another\n\nSaved from Stables Settings.")


@pytest.mark.parametrize("kind", ["sha256", "reftable", "shallow"])
def test_a_save_works_in_every_kind_of_clone(tmp_path, monkeypatch, kind):
    env = {"sha256": "GIT_DEFAULT_HASH", "reftable": "GIT_DEFAULT_REF_FORMAT"}.get(kind)
    if env:
        monkeypatch.setenv(env, kind)
    lib, seed, _ = _ready(tmp_path)
    if kind == "shallow":
        _push_upstream(seed)
        lib.cfg.repo = Path(lib.cfg.repo).as_uri()
        _git_out(lib.root, "fetch", "-q", "--depth=1", lib.cfg.repo, "+main:refs/remotes/origin/main")
        _git_out(lib.root, "checkout", "-q", "-B", "main", "origin/main")
        assert (lib.root / ".git" / "shallow").exists()
        lib.cfg.repo = str(tmp_path / "remote.git")
    for text in ("# First\n", "# Second\n"):
        asyncio.run(lib.owner_write(REL, text, "a note"))
        _saved(lib, text)


def test_a_save_keeps_the_mode_of_the_file(tmp_path):
    lib, seed, _ = _ready(tmp_path)
    asyncio.run(lib.owner_write(*PROFILE))
    _git_out(lib.root, "update-index", "--chmod=+x", REL)
    (lib.root / REL).chmod(0o755)
    _git_out(lib.root, "commit", "-qm", "mode"), _git_out(lib.root, "push", "-q")
    asyncio.run(lib.owner_write(*SECOND))
    assert _git_out(lib.root, "ls-tree", "HEAD", REL).startswith("100755")
    (lib.root / REL).chmod(0o600)
    before = (lib.root / REL).stat().st_mode
    _git_out(lib.root, "config", "core.fileMode", "false")
    asyncio.run(lib.owner_write(REL, "# Third\n", "third"))
    assert (lib.root / REL).stat().st_mode == before


def test_a_save_is_put_on_top_of_what_somebody_pushed_to_another_part_of_the_file(tmp_path, monkeypatch):
    lib, seed, note = _ready(tmp_path)
    text = "".join(f"line {n}\n" for n in range(20))
    asyncio.run(lib.owner_write(REL, text, "before"))
    _git_out(seed, "-c", "user.name=t", "-c", "user.email=t@t", "pull", "-q")

    def meanwhile(_args):
        if (seed / REL).read_text() == text:
            (seed / REL).write_text("Theirs\n" + text)
            _push_upstream(seed)
    with monkeypatch.context() as patch:
        _on_git(patch, push=meanwhile)
        asyncio.run(lib.owner_write(REL, text + "Mine\n", "mine"))
    _saved(lib, "Theirs\n" + text + "Mine\n")
    assert _git_out(lib.root, "log", "--format=%s") == "mine\ntwo\nbefore\none"


@pytest.mark.parametrize("arrived", [True, False], ids=["it arrived", "it did not"])
def test_a_push_that_ends_with_an_error_is_a_save_only_when_the_remote_has_it(tmp_path, monkeypatch, arrived):
    lib, _, _ = _ready(tmp_path)

    def broken(args):
        if arrived:
            subprocess.run(args, check=True, capture_output=True)
        return 128, "", "the connection was closed"
    with monkeypatch.context() as patch:
        _on_git(patch, push=broken)
        if arrived:
            assert asyncio.run(lib.owner_write(*SECOND))["pushed"]
        else:
            error = _error(lib.owner_write(*SECOND))
            assert "the connection was closed" in error and "not saved" in error and "saved locally" not in error
            assert not lib.last_commit.get("pushed") and not (lib.root / REL).exists()
    asyncio.run(lib.refresh(force=True))
    assert (lib.root / REL).exists() == arrived
    asyncio.run(lib.owner_write(REL, "# Third\n", "third"))
    _saved(lib, "# Third\n")


# --------------------------------------------------------------------------------------------------- git's own lock files

def _hook(root, name, body):
    """A hook of the clone that says it is there, then waits until somebody lets it go on."""
    hooks = root / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    here, go = root.parent / f"{name}.here", root.parent / f"{name}.go"
    hook = hooks / name
    hook.write_text(f'#!/bin/sh\n{body}\ntouch "{here.as_posix()}"\n'
                    f'n=0; while [ ! -e "{go.as_posix()}" ] && [ $n -lt 600 ]; do sleep 0.1; n=$((n+1)); done\n',
                    newline="\n")
    hook.chmod(0o755)
    return hook, here, go


def _let_go(hook, go):
    """Where a kill ends only git itself (Windows), the hook still runs, and git may end its work."""
    go.touch()
    for _ in range(100):
        try:
            return hook.unlink()
        except PermissionError:
            time.sleep(0.1)


def _until(there, seconds=30):
    end = time.monotonic() + seconds
    while not there():
        assert time.monotonic() < end
        time.sleep(0.05)


def _killed(lib, here, work="owner_write"):
    """A Server that is killed with every git it started, once `here` is there."""
    server = subprocess.Popen([sys.executable, "-c", SERVER, str(lib.root), lib.cfg.repo, work, "-", "-"], cwd=ROOT)
    _until(here.exists)
    started = psutil.Process(server.pid).children(recursive=True)
    for process in [server, *started]:
        with contextlib.suppress(psutil.NoSuchProcess):
            process.kill()
    server.wait(timeout=30)
    psutil.wait_procs(started, timeout=30)
    return service.MemoryLibrary(lib.cfg)


LOCKED = {"commit": ("pre-commit", ""), "push": ("reference-transaction", "refs/remotes/origin/"),
          "record": ("reference-transaction", "refs/notes/"), "folder": ("reference-transaction", "refs/heads/main")}


@pytest.mark.parametrize("work", ["save", "refresh"])
@pytest.mark.parametrize("at", LOCKED)
def test_the_lock_files_of_a_killed_git_do_not_block_the_next_step(tmp_path, at, work):
    """A real git is killed in the middle of its work, with its locks held."""
    lib, _, _ = _ready(tmp_path)
    name, ref = LOCKED[at]
    hook, here, go = _hook(lib.root, name, ref and f'[ "$1" = prepared ] && grep -q " {ref}" || exit 0')
    again = _killed(lib, here)
    _let_go(hook, go)
    if work == "refresh":
        asyncio.run(again.refresh())
        assert again.refresh_state == "ok", again.refresh_error
        assert _git_out(lib.root, "status", "--porcelain") == ""
    asyncio.run(again.owner_write(*SECOND))
    _saved(lib, "# Second\n")


def test_the_lock_files_of_a_killed_git_with_the_reftable_format_do_not_block_the_next_save(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_DEFAULT_REF_FORMAT", "reftable")
    lib, _, _ = _ready(tmp_path)
    monkeypatch.delenv("GIT_DEFAULT_REF_FORMAT")
    hook, here, go = _hook(lib.root, *(LOCKED["push"][0], '[ "$1" = prepared ] && grep -q " refs/remotes/" || exit 0'))
    again = _killed(lib, here)
    _let_go(hook, go)
    asyncio.run(again.owner_write(*SECOND))
    _saved(lib, "# Second\n")


@pytest.mark.parametrize("seen", [True, False], ids=["a git", "a git that can not be seen"])
@pytest.mark.parametrize("cut", ["commit", "fetch"])
def test_the_index_lock_of_a_running_git_is_not_removed(tmp_path, monkeypatch, cut, seen):
    """The owner commits in the clone after a save was cut off. In another container that git would not be seen."""
    monkeypatch.setattr(service, "GIT_WAIT", 1.0, raising=False)
    lib, _, note = _ready(tmp_path)
    again = _ended(lib, cut)
    tool = shutil.which("git")
    if not seen and os.name != "nt":  # git runs from no other folder there
        tool = shutil.copy(tool, tmp_path / ("owner-tool" + Path(tool).suffix))
    hook, here, go = _hook(lib.root, "pre-commit", "")
    note.write_text("# A\nmine\n")
    owner = subprocess.Popen([tool, "commit", "-qm", "mine", "--", OWN], cwd=lib.root)
    try:
        _until(here.exists)
        lock = lib.root / ".git" / "index.lock"
        before = lock.stat()
        for _ in range(2):
            assert "not saved" in _error(again.owner_write(*SECOND))
            asyncio.run(again.refresh(force=True))
            assert again.refresh_state in ("failed", "dirty")
        assert os.path.samestat(before, lock.stat())
    finally:
        go.touch()
        assert owner.wait(timeout=60) == 0
    _let_go(hook, go)
    head = _git_out(lib.root, "rev-parse", "HEAD")
    assert head[:10] in _error(again.owner_write(*SECOND))
    assert _git_out(lib.root, "rev-parse", "HEAD") == head and note.read_text() == "# A\nmine\n"


def test_the_branch_lock_of_a_running_git_is_not_removed(tmp_path, monkeypatch):
    """The owner commits after a save was cut off, and their git has the branch locked."""
    monkeypatch.setattr(service, "GIT_WAIT", 0.5)
    lib, _, note = _ready(tmp_path)
    again = _ended(lib, "commit")
    hook, here, go = _hook(lib.root, LOCKED["folder"][0], '[ "$1" = prepared ] && grep -q " refs/heads/main" || exit 0')
    note.write_text("# A\nmine\n")
    owner = subprocess.Popen(["git", "commit", "-qam", "mine"], cwd=lib.root)
    try:
        _until(here.exists)
        before = service.leftovers.lock_files(lib.root / ".git")
        assert "refs/heads/main.lock" in before
        for _ in range(2):
            assert "not saved" in _error(again.owner_write(*SECOND))
            asyncio.run(again.refresh(force=True))
        assert service.leftovers.lock_files(lib.root / ".git") == before
    finally:
        go.touch()
        assert owner.wait(timeout=60) == 0
    _let_go(hook, go)
    assert _git_out(lib.root, "rev-parse", "HEAD")[:10] in _error(again.owner_write(*SECOND))


def test_a_branch_lock_that_goes_within_ten_seconds_is_not_removed(tmp_path, monkeypatch):
    """A git that can't be seen has the branch locked for some seconds, after a save was cut off."""
    monkeypatch.setattr(service, "LOCK_WAIT", LOCK_WAIT)
    lib, _, note = _ready(tmp_path)
    again = _ended(lib, "commit")
    monkeypatch.setattr(service.leftovers, "git_at_work", lambda _root: [])
    hook, here, go = _hook(lib.root, LOCKED["folder"][0], '[ "$1" = prepared ] && grep -q " refs/heads/main" || exit 0')
    note.write_text("# A\nmine\n")
    owner = subprocess.Popen(["git", "commit", "-qam", "mine"], cwd=lib.root)

    async def check():
        save = asyncio.create_task(again.owner_write(*SECOND))
        await asyncio.sleep(4)
        go.touch()
        with pytest.raises(service.ToolError, match="1 commit made outside the approval flow"):
            await save
    try:
        _until(here.exists)
        asyncio.run(check())
    finally:
        go.touch()
        assert owner.wait(timeout=60) == 0
    _let_go(hook, go)
    assert _git_out(lib.root, "log", "-1", "--format=%s") == "mine"


@pytest.mark.parametrize("name", ["index.lock", "refs/remotes/origin/main.lock"])
@pytest.mark.parametrize("when", ["before the save", "after a cut"])
def test_a_lock_of_somebody_else_is_kept_and_the_error_says_what_to_do(tmp_path, monkeypatch, name, when):
    monkeypatch.setattr(service, "GIT_WAIT", 0.3, raising=False)
    lib, seed, _ = _ready(tmp_path)
    _push_upstream(seed)
    lock = lib.root / ".git" / name
    lock.write_text("")
    again = lib
    if when == "after a cut":
        again = _ended(lib, "fetch")
    error = _error(again.owner_write(*PROFILE))
    asyncio.run(again.refresh(force=True))
    for text in (error, again.refresh_error):
        assert name in text and "can be deleted" in text and str(tmp_path) not in text
    assert lock.exists() and not (lib.root / REL).exists()
    lock.unlink()
    asyncio.run(again.owner_write(*SECOND))
    _saved(lib, "# Second\n")


def test_a_git_that_outlives_its_server_is_waited_for(tmp_path):
    """The Server is killed, the git that moves the folder is not: it ends while the next Server is there already."""
    lib, seed, _ = _ready(tmp_path)
    attributes, here, go = _slow_checkout(lib, seed)
    server = subprocess.Popen([sys.executable, "-c", SERVER, str(lib.root), lib.cfg.repo, "refresh", "-", "-"], cwd=ROOT)
    _until(here.exists)
    server.kill()
    server.wait(timeout=30)
    again = service.MemoryLibrary(lib.cfg)

    async def check():
        save = asyncio.create_task(again.owner_write(*SECOND))
        await asyncio.sleep(1)
        assert not save.done()
        _let_go(attributes, go)
        await save
    asyncio.run(check())
    _saved(lib, "# Second\n")


# ------------------------------------------------------------------------------------------------------- the owner's work

def _mine(lib, kind):
    """Work of the owner in the folder. Returns the file, its text, and what names it."""
    file, other = lib.root / OWN, lib.root / "mine.txt"
    if kind == "new file":
        other.write_text("mine\n")
        return other, "mine\n", "mine.txt"
    file.write_text("# A\nmine\n")
    if kind != "edit":
        _git_out(lib.root, "add", OWN)
    if kind == "commit":
        _git_out(lib.root, "commit", "-qm", "mine")
        return file, "# A\nmine\n", _git_out(lib.root, "rev-parse", "HEAD")[:10]
    return file, "# A\nmine\n", OWN


@pytest.mark.parametrize("kind", ["edit", "new file", "staged", "commit"])
def test_work_of_the_owner_after_a_cut_is_kept_and_reported(tmp_path, kind):
    lib, seed, _ = _ready(tmp_path)
    again = _ended(lib, "commit")
    file, text, named = _mine(lib, kind)
    _push_upstream(seed)
    for _ in range(2):
        error = _error(again.owner_write(*SECOND))
        assert f"({named})" in error and "not saved" in error
        asyncio.run(again.refresh(force=True))
        assert again.refresh_state == ("diverged" if kind == "commit" else "dirty") and file.read_text() == text
    assert "mine" not in _git_out(lib.root, "-C", lib.cfg.repo, "log", "--format=%s", "main")


@pytest.mark.parametrize("work", ["refresh", "save"])
@pytest.mark.parametrize("kind", ["edit", "new file", "staged", "commit"])
def test_work_of_the_owner_that_comes_just_before_the_folder_moves_is_kept(tmp_path, monkeypatch, kind, work):
    """Between the look at the folder and the step that writes files there. The remote has other text for the same file."""
    lib, seed, _ = _ready(tmp_path)
    (seed / OWN).write_text("# A, theirs\n"), (seed / "mine.txt").write_text("theirs\n")
    _push_upstream(seed)
    made = []

    def meanwhile(_args):
        if not made:
            made.append(_mine(lib, kind))
    real = lib._changed_paths

    async def looked():
        answer = await real()
        meanwhile(None)
        return answer
    with monkeypatch.context() as patch:
        patch.setattr(lib, "_changed_paths", looked)
        if work == "save":
            assert "not saved" in _error(lib.owner_write(*SECOND))
        else:
            asyncio.run(lib.refresh(force=True))
            assert lib.refresh_state in ("dirty", "diverged", "failed")
    (file, text, named), = made
    assert file.read_text() == text
    asyncio.run(lib.refresh(force=True))
    assert lib.refresh_state in ("dirty", "diverged") and file.read_text() == text
    assert named in _git_out(lib.root, "status", "--porcelain") + _git_out(lib.root, "log", "-1", "--format=%H")


def test_a_save_of_a_file_that_the_owner_edits_meanwhile_says_both(tmp_path, monkeypatch):
    """The edit comes while the save is pushed: the remote has the save, and the folder keeps the edit."""
    lib, _, _ = _ready(tmp_path)
    asyncio.run(lib.owner_write(REL, "# Before\n", "before"))
    _approvals(lib)

    async def save():
        args = await _propose(lib, "first", "# First\n")
        with monkeypatch.context() as patch:
            _on_git(patch, push=lambda _args: (lib.root / REL).write_text("# Mine\n") and None)
            return await lib.call("memory_write", args, session={"id": "s1"}, call_id="first")
    answer = asyncio.run(save())
    assert answer.startswith("Saved:") and "could not follow" in answer and REL in answer.partition("could not follow")[2]
    assert lib.refresh_state == "dirty" and (lib.root / REL).read_text() == "# Mine\n"
    assert _git_out(lib.root, "-C", lib.cfg.repo, "show", f"main:{REL}") == "# First"
    asyncio.run(lib.refresh(force=True))
    assert lib.changed_paths == [REL]
    (lib.root / REL).write_text("# Before\n")
    assert "could not follow" in lib.last_commit["note"]
    asyncio.run(lib.refresh(force=True))
    _saved(lib, "# First\n")
    assert lib.last_commit["pushed"] and "note" not in lib.last_commit  # it has followed


def test_the_answer_to_a_save_from_settings_says_that_the_folder_could_not_follow(tmp_path, monkeypatch):
    lib, _, _ = _ready(tmp_path)
    asyncio.run(lib.owner_write(REL, "# Before\n", "before"))
    _on_git(monkeypatch, push=lambda _args: (lib.root / REL).write_text("# Mine\n") and None)
    saved = asyncio.run(lib.owner_write(REL, "# First\n", "first"))
    assert saved["pushed"] and REL in saved["note"]


def _ignored(lib, *names):
    (lib.root / ".git" / "info").mkdir(exist_ok=True)
    (lib.root / ".git" / "info" / "exclude").write_text("\n".join(names) + "\n", newline="\n")


@pytest.mark.parametrize("work", ["refresh", "save"])
def test_an_ignored_file_of_the_owner_is_kept_when_the_remote_adds_its_path(tmp_path, work):
    lib, seed, _ = _ready(tmp_path)
    _ignored(lib, "draft.md")
    (lib.root / "draft.md").write_text("mine\n")
    (seed / "draft.md").write_text("theirs\n")
    _push_upstream(seed)
    for _ in range(2):
        if work == "save":
            assert "draft.md" in _error(lib.owner_write(*SECOND))
        asyncio.run(lib.refresh(force=True))
        assert lib.refresh_state == "failed" and "draft.md" in lib.refresh_error
        assert (lib.root / "draft.md").read_text() == "mine\n"
    (lib.root / "draft.md").unlink()
    asyncio.run(lib.owner_write(*SECOND))
    _saved(lib, "# Second\n")


@pytest.mark.parametrize("ignored", [False, True])
def test_a_file_of_the_owner_in_an_empty_library_is_kept_when_the_remote_gets_its_path(tmp_path, ignored):
    """On a branch without a commit git writes over an ignored file even when it is told not to."""
    lib, _ = _new(tmp_path)
    lib.cfg.repo = str(tmp_path / "empty.git")
    _git_out(tmp_path, "init", "-q", "--bare", "-b", "main", lib.cfg.repo)
    asyncio.run(lib.refresh(force=True))
    if ignored:
        _ignored(lib, OWN)
    _git_out(tmp_path / "seed", "push", "-q", lib.cfg.repo, "HEAD:main")
    real = lib._move

    async def meanwhile(*args, **how):
        (lib.root / OWN).parent.mkdir(parents=True, exist_ok=True)
        (lib.root / OWN).write_text("mine\n")
        return await real(*args, **how)
    lib._move = meanwhile
    for _ in range(2):
        asyncio.run(lib.refresh(force=True))
        assert lib.refresh_state == "dirty" and lib.changed_paths == [OWN] and (lib.root / OWN).read_text() == "mine\n"


@pytest.mark.parametrize("at", [("switch", "-q", "--detach"), ("switch", "-q", "-c", "mine", "--no-track")],
                         ids=["detached", "branch without upstream"])
def test_a_save_where_no_branch_follows_the_remote_says_so(tmp_path, at):
    lib, _, _ = _ready(tmp_path)
    _git_out(lib.root, *at)
    assert "on no branch that follows one of the remote's" in _error(lib.owner_write(*SECOND))
    assert not (lib.root / REL).exists()


# ------------------------------------------------------------------- what is pushed: the remote's state and the save on top

def _second_remote(lib, name="other"):
    """A remote of the owner's that has a commit which origin doesn't have. The clone's branch has it, too."""
    other = lib.root.parent / f"{name}.git"
    _git_out(lib.root.parent, "clone", "-q", "--bare", lib.cfg.repo, str(other))
    _git_out(lib.root, "remote", "add", name, str(other))
    (lib.root / "own.md").write_text("private\n")
    _git_out(lib.root, "add", "own.md"), _git_out(lib.root, "commit", "-qm", "not for origin")
    _git_out(lib.root, "push", "-q", name, "main")
    return other


def _not_at(repo, *branches):
    for branch in branches or ["main"]:
        assert "not for origin" not in _git_out(repo, "log", "--format=%s", branch)


def _config(lib, *settings):
    for name, value in settings:
        _git_out(lib.root, "config", *(("--add",) if name.endswith("fetch") else ()), name, value)


@pytest.mark.parametrize("follows", ["a local branch", "a second remote", "a second remote, by its address", "nothing that is there"])
def test_a_commit_that_origin_does_not_have_is_never_pushed_by_a_save(tmp_path, follows):
    lib, _, _ = _ready(tmp_path)
    other = _second_remote(lib)
    if follows == "a local branch":
        _git_out(lib.root, "switch", "-q", "-c", "mine", "--track", "main")
    elif follows == "nothing that is there":  # git has no name for origin's branch then, and only `other` has the commit
        _git_out(lib.root, "config", "--unset-all", "remote.origin.fetch")
        _config(lib, ("remote.origin.fetch", "+refs/heads/else*:refs/remotes/origin/else*"))
        _git_out(lib.root, "update-ref", "-d", "refs/remotes/origin/main")
    else:
        _git_out(lib.root, "branch", "-q", "-u", "other/main")
        if "address" in follows:
            _config(lib, ("branch.main.remote", str(other)))
    head = _git_out(lib.root, "rev-parse", "HEAD")
    error = _error(lib.owner_write(*SECOND))
    assert "not saved" in error and ("git branch -u origin/" in error or "made outside the approval flow" in error)
    _not_at(lib.cfg.repo)
    assert _git_out(lib.root, "-C", lib.cfg.repo, "for-each-ref", "--format=%(refname)") == "refs/heads/main"
    assert _git_out(lib.root, "rev-parse", "HEAD") == head and not (lib.root / REL).exists()


SETTINGS = {
    "remote.pushDefault": [("remote.pushDefault", "other")],
    "branch.<name>.pushRemote": [("branch.main.pushRemote", "other")],
    "push.default matching": [("push.default", "matching")],
    "push.default nothing": [("push.default", "nothing")],
    "several fetch refspecs": [("remote.origin.fetch", "+refs/heads/main:refs/remotes/else/main"),
                               ("remote.origin.fetch", "+refs/heads/*:refs/remotes/more/*")],
    "remote.<name>.push": [("remote.origin.push", "refs/heads/*:refs/heads/*")],
    "push.followTags": [("push.followTags", "true")],
}


@pytest.mark.parametrize("settings", SETTINGS.values(), ids=SETTINGS)
def test_a_save_pushes_just_itself_to_origin_whatever_the_push_settings_are(tmp_path, settings):
    """The owner has a commit on another branch, and a tag, that origin doesn't have."""
    lib, _, _ = _ready(tmp_path)
    other = _second_remote(lib)
    _git_out(lib.root, "branch", "mine"), _git_out(lib.root, "reset", "-q", "--keep", "origin/main")
    _git_out(lib.root, "tag", "-am", "not for origin", "private")
    _config(lib, *settings)
    before = _git_out(other, "for-each-ref")
    asyncio.run(lib.owner_write(*SECOND))
    _saved(lib, "# Second\n")
    assert _git_out(lib.cfg.repo, "for-each-ref", "--format=%(refname)") == "refs/heads/main"
    assert _git_out(lib.cfg.repo, "log", "--format=%s", "main") == "another\none"
    assert _git_out(other, "for-each-ref") == before


@pytest.mark.parametrize("setting", ["url.<x>.pushInsteadOf", "remote.<name>.pushurl"])
@pytest.mark.parametrize("same", [True, False], ids=["the same state", "another state"])
def test_a_save_is_only_pushed_to_where_the_remote_s_state_is(tmp_path, setting, same):
    """Git pushes to another address than it fetches from."""
    lib, seed, _ = _ready(tmp_path)
    there = tmp_path / "there.git"
    _git_out(tmp_path, "clone", "-q", "--bare", lib.cfg.repo, str(there))
    if not same:
        _push_upstream(seed)
    _config(lib, (f"url.{there}.pushInsteadOf", lib.cfg.repo) if "url." in setting else ("remote.origin.pushurl", str(there)))
    before = _git_out(there, "log", "--format=%s", "main")
    if same:
        asyncio.run(lib.owner_write(*SECOND))
        assert _git_out(there, "log", "--format=%s", "main") == f"another\n{before}"
    else:
        assert "not saved" in _error(lib.owner_write(*SECOND))
        assert _git_out(there, "log", "--format=%s", "main") == before and not (lib.root / REL).exists()


@pytest.mark.parametrize("library", ["with files", "empty"])
def test_nothing_is_pushed_when_git_does_not_name_the_commit(tmp_path, monkeypatch, library):
    """A push of no commit would delete the remote's branch."""
    lib, _, _ = _ready(tmp_path)
    if library == "empty":
        lib.cfg.repo, lib.root = str(tmp_path / "empty.git"), tmp_path / "second"
        _git_out(tmp_path, "init", "-q", "--bare", "-b", "main", lib.cfg.repo)
        asyncio.run(lib.refresh(force=True))
        _git_out(lib.root, "config", "user.name", "t"), _git_out(lib.root, "config", "user.email", "t@t")
    in_save = str(lib.root.resolve() / ".git" / service.leftovers.SAVE)
    ran = _on_git(monkeypatch, **{"rev-parse": lambda args: (128, "", "no answer") if args[2] == in_save else None})
    assert "git rev-parse failed" in _error(lib.owner_write(*SECOND))
    assert "push" not in ran


def test_a_commit_that_was_taken_out_of_the_remote_does_not_come_back_with_a_save(tmp_path):
    """The clone is set to keep its own idea of the remote's branch, so a fetch fails instead of taking it back."""
    lib, seed, _ = _ready(tmp_path)
    old = _git_out(seed, "rev-parse", "HEAD")
    _push_upstream(seed)
    asyncio.run(lib.refresh(force=True))
    _git_out(lib.root, "config", "remote.origin.fetch", "refs/heads/*:refs/remotes/origin/*")
    _git_out(lib.cfg.repo, "update-ref", "refs/heads/main", old)
    assert "not saved" in _error(lib.owner_write(*SECOND))
    assert _git_out(lib.cfg.repo, "log", "--format=%s", "main") == "one" and not (lib.root / REL).exists()


# --------------------------------------------------------------------------------------------- a filter that keeps the text

def _filter(lib, where):
    """A filter that keeps a file's text in the .git it runs in, and gives git only a name for it, as Git LFS does."""
    scripts = {"clean": 'd="$(git rev-parse --absolute-git-dir)/store"; mkdir -p "$d"; cat > "$d/new"\n'
                        'h=$(git hash-object --no-filters "$d/new"); mv "$d/new" "$d/$h"; echo "kept $h"',
               "smudge": 'read -r _ h; cat "$(git rev-parse --absolute-git-dir)/store/$h"'}
    for name, body in scripts.items():
        script = lib.root.parent / f"{name}.sh"
        script.write_text(f"#!/bin/sh\n{body}\n", newline="\n")
        _git_out(lib.root, "config", f"filter.keep.{name}", f'sh "{script.as_posix()}"')
    _git_out(lib.root, "config", "filter.keep.required", "true")
    line = f"{REL} filter=keep\n"
    if where == ".gitattributes":
        (lib.root / where).write_text(line, newline="\n")
        _git_out(lib.root, "add", where), _git_out(lib.root, "commit", "-qm", "filter"), _git_out(lib.root, "push", "-q")
    elif where == "info/attributes":
        (lib.root / ".git" / "info").mkdir(exist_ok=True)
        (lib.root / ".git" / where).write_text(line, newline="\n")
    else:
        (lib.root.parent / "attributes").write_text(line, newline="\n")
        _git_out(lib.root, "config", "core.attributesFile", (lib.root.parent / "attributes").as_posix())


@pytest.mark.parametrize("where", [".gitattributes", "info/attributes", "core.attributesFile"])
def test_a_save_of_a_file_with_a_filter_is_refused_and_changes_nothing(tmp_path, where):
    lib, _, _ = _ready(tmp_path)
    _filter(lib, where)
    lib.cfg.categories = ["projects"]
    (lib.root / REL).write_text("# Before\n")
    _git_out(lib.root, "add", REL), _git_out(lib.root, "commit", "-qm", "before"), _git_out(lib.root, "push", "-q")
    head = _git_out(lib.root, "rev-parse", "HEAD")
    error = _error(lib.owner_write(*SECOND))
    assert "filter" in error and "keep" in error and "not saved" in error
    assert (lib.root / REL).read_text() == "# Before\n" and _git_out(lib.root, "status", "--porcelain") == ""
    assert _git_out(lib.root, "rev-parse", "HEAD") == _git_out(lib.cfg.repo, "rev-parse", "main") == head
    asyncio.run(lib.owner_write(OWN, "# A, new\n", "another file"))  # one without a filter
    _saved(lib, "# A, new\n", OWN)


def test_a_save_of_a_file_that_gets_a_filter_meanwhile_is_refused(tmp_path, monkeypatch):
    lib, seed, _ = _ready(tmp_path)
    asked = []

    def meanwhile(_args):
        if not asked:
            (seed / ".gitattributes").write_text(f"{REL} filter=keep\n", newline="\n")
            _push_upstream(seed)
        asked.append(1)
    _on_git(monkeypatch, push=meanwhile)
    assert "filter" in _error(lib.owner_write(*SECOND)) and len(asked) == 1
    assert _git_out(lib.cfg.repo, "log", "--format=%s", "main") == "two\none"


# ------------------------------------------------------------------------------------------------------------------- errors

def test_a_folder_that_can_not_be_written_is_still_read_and_says_so(tmp_path, monkeypatch):
    lib, _, _ = _ready(tmp_path)
    lib.cfg.categories, lib.cfg.refresh_minutes = ["projects"], 0

    def refused(*_args):
        raise PermissionError(13, "Permission denied", str(lib.root))
    with monkeypatch.context() as patch:
        patch.setattr(service.leftovers, "write_mark", refused)
        assert OWN in asyncio.run(lib.call("memory_index", {}))
        assert lib.refresh_state == "failed" and "can't be used: Permission denied" in lib.refresh_error
        assert "can't be used: Permission denied" in _error(lib.owner_write(*SECOND))
    asyncio.run(lib.owner_write(*SECOND))
    _saved(lib, "# Second\n")


@pytest.mark.parametrize("what", [".git", "the folder"])
def test_a_file_in_place_of_the_clone_is_named_each_time(tmp_path, what):
    """And the folder is let go: the next step isn't told that another process is at work there."""
    lib, _ = _new(tmp_path)
    if what == ".git":
        lib.root.mkdir()
        (lib.root / "mine.txt").write_text("mine")
    (lib.root / ".git" if what == ".git" else lib.root).write_text("mine")
    for _ in range(2):
        with contextlib.suppress(service.ToolError):
            asyncio.run(lib.refresh(force=True))
        assert lib.refresh_state == "failed" and lib.refresh_error and "another process" not in lib.refresh_error
        assert "not saved" in _error(lib.owner_write(*SECOND))
    assert (lib.root / ".git" if what == ".git" else lib.root).read_text() == "mine"


def test_a_clean_up_that_fails_lets_the_folder_go_and_the_save_stands(tmp_path, monkeypatch):
    lib, _, _ = _ready(tmp_path)

    def refused(_path):
        raise OSError(39, "Directory not empty")
    with monkeypatch.context() as patch:
        patch.setattr(service, "remove_tree", refused)
        assert asyncio.run(lib.owner_write(REL, "# First\n", "first"))["pushed"]
    asyncio.run(lib.owner_write(*SECOND))
    _saved(lib, "# Second\n")


@pytest.mark.parametrize("how", ["the branch is gone", "an old commit in an empty library"])
def test_a_save_keeps_the_library_s_other_files_when_the_remote_has_no_such_branch(tmp_path, monkeypatch, how):
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t"), monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@t")
    lib, _, _ = _ready(tmp_path)
    if how == "the branch is gone":
        _git_out(lib.root, "config", "fetch.prune", "true")
        _git_out(tmp_path, "-C", lib.cfg.repo, "branch", "-m", "main", "renamed")
        kept = OWN
    else:
        lib.cfg.repo, lib.root, kept = str(tmp_path / "empty.git"), tmp_path / "second", "old.md"
        _git_out(tmp_path, "init", "-q", "--bare", "-b", "main", lib.cfg.repo)
        asyncio.run(lib.refresh(force=True))
        (lib.root / kept).write_text("old\n")
        _git_out(lib.root, "add", kept), _git_out(lib.root, "commit", "-qm", "old")
        head = _git_out(lib.root, "rev-parse", "HEAD")
        _git_out(lib.root, "notes", "--ref", service.RECORD_REF, "add", "-m", head, head)
    asyncio.run(lib.owner_write(*SECOND))
    _saved(lib, "# Second\n")
    assert kept in _git_out(lib.root, "ls-tree", "-r", "--name-only", "HEAD").split("\n")


def test_a_save_to_an_ignored_file_is_refused_and_changes_nothing(tmp_path):
    lib, _, _ = _ready(tmp_path)
    _ignored(lib, REL)
    (lib.root / REL).write_text("mine\n")
    head = _git_out(lib.root, "rev-parse", "HEAD")
    assert "ignore" in _error(lib.owner_write(*SECOND))
    assert (lib.root / REL).read_text() == "mine\n"
    assert _git_out(lib.root, "-C", lib.cfg.repo, "rev-parse", "main") == head


@pytest.mark.parametrize("kind", ["nothing", "edit", "new file", "staged", "commit", "ignored"])
def test_the_commit_that_an_older_version_left_is_dropped_but_nothing_of_the_owner(tmp_path, monkeypatch, kind):
    lib, seed, _ = _ready(tmp_path)
    _left_commit(lib)
    (seed / OWN).write_text("# A, theirs\n"), (seed / "mine.txt").write_text("theirs\n")
    _push_upstream(seed)
    if kind == "ignored":
        _ignored(lib, "mine.txt")
        (lib.root / "mine.txt").write_text("mine\n")
    made = []
    real = lib._local_commits

    async def looked(upstream):
        answer = await real(upstream)
        if kind not in ("nothing", "ignored") and not made:
            made.append(_mine(lib, kind))
        return answer
    with monkeypatch.context() as patch:
        patch.setattr(lib, "_local_commits", looked)
        if kind != "nothing":
            assert "not saved" in _error(lib.owner_write(*SECOND))
    if kind == "nothing":
        asyncio.run(lib.owner_write(*SECOND))
        return _saved(lib, "# Second\n")
    if kind == "ignored":
        assert (lib.root / "mine.txt").read_text() == "mine\n"
    for file, text, _named in made:
        assert file.read_text() == text


def test_a_file_that_an_older_version_left_is_kept_and_the_error_says_what_to_do(tmp_path):
    lib, _, _ = _ready(tmp_path)
    (lib.root / REL).write_text("# First\n")
    _git_out(lib.root, "add", REL)
    error = _error(lib.owner_write(*SECOND))
    assert f"({REL})" in error and "commit and push them, or to move them out of the clone" in error
    assert (lib.root / REL).read_text() == "# First\n"


# -------------------------------------------------------------------------------------------- the folder, half way moved

def _slow_checkout(lib, seed):
    """The remote gets three files, and git is held in the clone while it writes the second of them."""
    for name in ("b.md", "c.md", "d.md"):
        (seed / "categories" / "projects" / name).write_text(f"# {name}\n")
    (seed / OWN).write_text("# A, second version\n")
    for args in (("add", "."), ("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "two"), ("push", "-q")):
        _git_out(seed, *args)
    hook, here, go = _hook(lib.root, "smudge", "")
    with hook.open("a", newline="\n") as f:
        f.write("cat\n")
    _git_out(lib.root, "config", "filter.slow.smudge", f'sh "{hook.as_posix()}"')
    attributes = lib.root / ".git" / "info" / "attributes"
    attributes.parent.mkdir(exist_ok=True)
    attributes.write_text("categories/projects/c.md filter=slow\n", newline="\n")
    return attributes, here, go


@pytest.mark.parametrize("work", ["refresh", "save"])
def test_a_cancel_while_the_folder_moves_ends_at_once_and_the_folder_is_complete(tmp_path, work):
    lib, seed, _ = _ready(tmp_path)
    attributes, here, go = _slow_checkout(lib, seed)

    async def check():
        task = asyncio.create_task(lib.refresh(force=True) if work == "refresh" else lib.owner_write(*PROFILE))
        await asyncio.to_thread(_until, here.exists)
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=10)
        assert done and task.cancelled()
        _let_go(attributes, go)
        await lib.refresh()
        assert lib.refresh_state == "ok", lib.refresh_error
        await lib.owner_write(*SECOND)
    asyncio.run(check())
    _saved(lib, "# Second\n")
    assert (lib.root / "categories/projects/d.md").read_text() == "# d.md\n"


@pytest.mark.parametrize("work", ["refresh", "save"])
def test_a_git_that_is_killed_while_the_server_lives_is_no_success(tmp_path, work):
    """It says nothing when it ends. The step after it completes the folder."""
    lib, seed, _ = _ready(tmp_path)
    attributes, here, go = _slow_checkout(lib, seed)

    async def check():
        task = asyncio.create_task(lib.refresh(force=True) if work == "refresh" else lib.owner_write(*PROFILE))
        await asyncio.to_thread(_until, here.exists)
        started = psutil.Process().children(recursive=True)
        for process in started:
            with contextlib.suppress(psutil.NoSuchProcess):
                process.kill()
        _let_go(attributes, go)
        if work == "refresh":
            await task
            assert lib.refresh_state == "failed" and lib.refresh_error
        else:
            with pytest.raises(service.ToolError, match="not saved"):
                await task
        await lib.refresh(force=True)
        assert lib.refresh_state == "ok", lib.refresh_error
        await lib.owner_write(*SECOND)
    asyncio.run(check())
    _saved(lib, "# Second\n")
    assert (lib.root / "categories/projects/d.md").read_text() == "# d.md\n"


ENDED, FAILED = (-9, "", ""), (128, "", "fatal: out of memory")


def _each_command(monkeypatch, make, work, side, answer, then=lambda _lib: None):
    """A library from `make`, once for each git command that `work` runs on it. That command gives `answer`, before or after
    it did its work. Gives the library after that, and the command."""
    for turn in range(60):
        lib, real, ran = make(turn), service.run_cmd, []

        async def run_cmd(args, *, real=real, ran=ran, lib=lib, turn=turn, **kwargs):
            ran.append(_named(args))
            if len(ran) != turn + 1:
                return await real(args, **kwargs)
            if side == "after":
                await real(args, **kwargs)
            then(lib)
            return answer
        with monkeypatch.context() as patch:
            patch.setattr(service, "run_cmd", run_cmd)
            with contextlib.suppress(service.ToolError):
                asyncio.run(lib.owner_write(*PROFILE) if work == "save" else lib.refresh(force=True))
        if len(ran) <= turn:
            assert turn > 5
            return
        yield lib, f"{ran[turn]}, command {turn + 1}"
    pytest.fail("there is no end to it")


def _next_save(lib, at):
    try:
        asyncio.run(lib.owner_write(*SECOND))
    except service.ToolError as e:
        pytest.fail(f"{at}: {e}")
    _saved(lib, "# Second\n")


@pytest.mark.parametrize("edit, answer", [("", ENDED), ("", FAILED), (OWN, ENDED), (REL, ENDED)],
                         ids=["ended", "failed", "ended, an edit", "ended, an edit of the same file"])
@pytest.mark.parametrize("side", ["before", "after"])
@pytest.mark.parametrize("work", ["refresh", "save"])
def test_a_git_that_ends_or_fails_at_any_command_does_no_harm(tmp_path, monkeypatch, work, side, edit, answer):
    def make(turn):
        (tmp_path / str(turn)).mkdir()
        lib, seed, _ = _ready(tmp_path / str(turn))
        (seed / OWN).write_text("# A, theirs\n")
        _push_upstream(seed)
        return lib

    def then(lib):
        if edit:
            mine = lib.root / edit
            mine.write_text((mine.read_text() if mine.exists() else "") + "MINE\n")
    for lib, at in _each_command(monkeypatch, make, work, side, answer, then):
        asyncio.run(lib.refresh(force=True))
        if edit:
            assert "MINE" in (lib.root / edit).read_text(), at
            assert (lib.refresh_state, lib.changed_paths) == ("dirty", [edit]), at
            (lib.root / edit).rename(lib.root.parent / "mine")  # the owner puts the file back as it was
            if _git_out(lib.root, "ls-files", edit):
                _git_out(lib.root, "restore", edit)
        else:
            assert lib.refresh_state == "ok", (at, lib.refresh_error)
        _next_save(lib, at)


@pytest.mark.parametrize("answer", [ENDED, FAILED], ids=["ended", "failed"])
@pytest.mark.parametrize("side", ["before", "after"])
def test_a_git_that_ends_or_fails_at_any_command_of_a_first_copy_does_no_harm(tmp_path, monkeypatch, side, answer):
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t"), monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@t")

    def make(turn):
        (tmp_path / str(turn)).mkdir()
        return _new(tmp_path / str(turn))[0]
    for lib, at in _each_command(monkeypatch, make, "refresh", side, answer):
        assert lib.refresh_state == "ok" or lib.refresh_error, at
        asyncio.run(lib.refresh(force=True))
        assert lib.refresh_state == "ok", (at, lib.refresh_error)
        _whole(lib)
        _next_save(lib, at)


def test_a_clone_whose_branch_is_damaged_is_not_taken_for_an_empty_one(tmp_path):
    """Git says just the same of it: that there is no commit."""
    lib, seed, note = _ready(tmp_path)
    _push_upstream(seed)
    branch, index = lib.root / ".git" / "refs" / "heads" / "main", (lib.root / ".git" / "index").read_bytes()
    branch.write_text("junk\n")
    asyncio.run(lib.refresh(force=True))
    assert lib.refresh_state != "ok" and "not saved" in _error(lib.owner_write(*SECOND))
    assert (lib.root / ".git" / "index").read_bytes() == index and note.read_text() == "# A\n"
    assert branch.read_text() == "junk\n"


def _half_way(lib, seed, part=None):
    """The folder of a Server that was killed with its git while that wrote `b.md`, `c.md` and `d.md`, after a.md: it
    was at c.md, of which `part` is there."""
    attributes, here, go = _slow_checkout(lib, seed)
    again = _killed(lib, here, "refresh")
    _let_go(attributes, go)
    assert (lib.root / "categories/projects/b.md").exists() and not (lib.root / "categories/projects/d.md").exists()
    (lib.root / "categories/projects/c.md").unlink(missing_ok=True)
    if part is not None:
        (lib.root / "categories/projects/c.md").write_text(part)
    return again


@pytest.mark.parametrize("part", [None, "", "# c"], ids=["missing", "empty", "a part"])
@pytest.mark.parametrize("work", ["refresh", "save"])
def test_a_half_way_moved_folder_is_completed(tmp_path, work, part):
    lib, seed, _ = _ready(tmp_path)
    again = _half_way(lib, seed, part)
    if work == "refresh":
        asyncio.run(again.refresh())
        assert again.refresh_state == "ok", again.refresh_error
    asyncio.run(again.owner_write(*SECOND))
    _saved(lib, "# Second\n")
    assert (lib.root / "categories/projects/c.md").read_text() == "# c.md\n"


@pytest.mark.parametrize("name, text", [
    (OWN, "# A\nmine\n"), (OWN, "# A, sec"), ("categories/projects/b.md", "# b.md\nmine\n"),
    ("categories/projects/c.md", "# c, mine\n"), ("categories/projects/d.md", "mine\n"),
    ("categories/projects/d.md", "# d"), ("mine.txt", "mine\n")],
    ids=["written file", "start of a written file", "written new file", "the file git was at", "file to come",
         "start of a file to come", "other file"])
def test_an_edit_of_the_owner_in_a_half_way_moved_folder_is_kept_and_only_it_is_named(tmp_path, name, text):
    lib, seed, _ = _ready(tmp_path)
    again = _half_way(lib, seed)
    (lib.root / name).write_text(text)
    for _ in range(2):
        asyncio.run(again.refresh(force=True))
        assert again.refresh_state == "dirty" and again.changed_paths == [name]
        assert f"({name})" in _error(again.owner_write(*SECOND))
        assert (lib.root / name).read_text() == text
    assert not (lib.root / ".git" / "index.lock").exists()  # git works for the owner meanwhile
    (lib.root / name).unlink()
    if name == OWN:
        _git_out(lib.root, "checkout", "-q", "--", OWN)
    asyncio.run(again.owner_write(*SECOND))
    _saved(lib, "# Second\n")


def test_a_file_that_the_owner_deletes_in_a_half_way_moved_folder_stays_deleted(tmp_path):
    lib, seed, _ = _ready(tmp_path)
    again = _half_way(lib, seed, "# c.md\n")
    (lib.root / OWN).unlink()
    asyncio.run(again.refresh(force=True))
    assert again.refresh_state == "dirty" and again.changed_paths == [OWN] and not (lib.root / OWN).exists()


def test_a_commit_of_the_owner_in_a_half_way_moved_folder_is_kept(tmp_path):
    lib, seed, _ = _ready(tmp_path)
    again = _half_way(lib, seed)
    (lib.root / "mine.txt").write_text("mine\n")
    asyncio.run(again.refresh(force=True))  # says so, and lets git work there
    _git_out(lib.root, "add", "-A"), _git_out(lib.root, "commit", "-qm", "mine")
    head = _git_out(lib.root, "rev-parse", "HEAD")
    for _ in range(2):
        asyncio.run(again.refresh(force=True))
        assert again.refresh_state == "diverged" and _git_out(lib.root, "rev-parse", "HEAD") == head
    assert head[:10] in _error(again.owner_write(*SECOND))


def test_a_half_way_moved_folder_with_very_many_files_is_completed(tmp_path, monkeypatch):
    """More of them than an answer of git's can name that comes through run_cmd, which cuts it."""
    lib, seed, _ = _ready(tmp_path)
    for n in range(60):
        (seed / "categories" / "projects" / f"{n:02}.md").write_text(f"# {n}\n")
    _push_upstream(seed)
    monkeypatch.setattr("harness.sandbox.CappedStream", lambda: CappedStream(1000))
    again = _ended(lib, "merge", "before", "refresh")
    for n in range(50):
        (lib.root / "categories" / "projects" / f"{n:02}.md").write_text(f"# {n}\n")
    (lib.root / "categories" / "projects" / "50.md").write_text("")
    asyncio.run(again.refresh())
    assert again.refresh_state == "ok", again.refresh_error
    assert _git_out(lib.root, "status", "--porcelain") == "" and len(list(lib.root.rglob("[0-9][0-9].md"))) == 60


@pytest.mark.parametrize("text", ["", '{"locks": [], "mo', "[]", '{"locks": 1, "move": "x"}', '{"move": ["x", "y"]}'])
def test_a_mark_that_can_not_be_read_accounts_for_nothing(tmp_path, text):
    lib, seed, _ = _ready(tmp_path)
    again = _half_way(lib, seed)
    mark = lib.root / ".git" / "agent-harness-memory-library.json"
    assert mark.exists()
    mark.write_text(text)
    asyncio.run(again.refresh(force=True))
    assert again.refresh_state == "dirty" and OWN in again.changed_paths
    _git_out(lib.root, "reset", "-q", "--hard"), _git_out(lib.root, "clean", "-qfd")
    asyncio.run(again.owner_write(*SECOND))
    _saved(lib, "# Second\n")


# ------------------------------------------------------------------------------------------------------- the first copy

def _new(tmp_path):
    """A library that isn't copied yet."""
    lib, seed, _, m = _library(tmp_path)
    m.db.close()
    lib.cfg.writes, lib.cfg.profile_path = True, REL
    return lib, seed


def _killed_copy(root, *files):
    """The folder as a `git clone` that was killed early leaves it, and `files` besides."""
    _git_out(root.parent, "init", "-q", "-b", "main", str(root))
    _git_out(root, "config", "remote.origin.url", "somewhere")
    (root / ".git" / "objects" / "pack" / "tmp_pack_a1B2c3").write_bytes(b"PACK")
    for name in files:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("x = 1\n")


def _whole(lib):
    assert lib.refresh_state == "ok", lib.refresh_error
    assert (lib.root / OWN).read_text() == "# A\n" and _git_out(lib.root, "status", "--porcelain") == ""
    assert not [p.name for p in lib.root.iterdir() if p.name.startswith(".agent-harness")]


@pytest.mark.parametrize("locks", [(), (".git/config.lock",), (".git/shallow.lock",)], ids=["no lock", "config", "shallow"])
def test_a_first_copy_that_was_cut_off_is_made_again(tmp_path, locks):
    lib, _ = _new(tmp_path)
    _killed_copy(lib.root, *locks)
    asyncio.run(lib.refresh())
    _whole(lib)


def _really_killed_copy(lib, when):
    """A `git clone` into the folder that is killed while it waits for the remote, or as it writes its first ref."""
    if os.name == "nt":  # a kill ends only git itself there, and what it started goes on with the copy
        return _killed_copy(lib.root)
    here, slow = lib.root.parent / "clone.here", lib.root.parent / "template" / "hooks" / "reference-transaction"
    slow.parent.mkdir(parents=True)
    slow.write_text(f'#!/bin/sh\ntouch "{here.as_posix()}"\nsleep 20\n', newline="\n")
    slow.chmod(0o755)
    how = ["-u", slow.as_posix()] if when == "asking" else [f"--template={slow.parent.parent.as_posix()}"]
    lib.cfg.repo = Path(lib.cfg.repo).as_uri()  # not copied file by file
    clone = subprocess.Popen(["git", "clone", "-q", *how, "--", lib.cfg.repo, str(lib.root)], stderr=subprocess.DEVNULL,
                             start_new_session=True)
    _until(here.exists)
    os.killpg(clone.pid, signal.SIGKILL)
    clone.wait(timeout=30)
    (lib.root / ".git" / "hooks" / "reference-transaction").unlink(missing_ok=True)


def _old_refresh(lib):
    """What a version without the repair did with such a folder at each refresh."""
    for args in (("fetch", "-q", "origin"), ("pull", "-q", "--ff-only")):
        subprocess.run(["git", "-C", str(lib.root), *args], capture_output=True)


@pytest.mark.parametrize("state", ["no branch yet", "no files yet"])
def test_a_first_copy_with_the_reftable_format_that_was_cut_off_is_made_again(tmp_path, monkeypatch, state):
    """Its HEAD file says the same in every state, and its log of HEAD is no file."""
    lib, _ = _new(tmp_path)
    monkeypatch.setenv("GIT_DEFAULT_REF_FORMAT", "reftable")
    if state == "no branch yet":
        _killed_copy(lib.root)
    else:
        _git_out(tmp_path, "clone", "-q", "--no-checkout", lib.cfg.repo, str(lib.root))
    asyncio.run(lib.refresh())
    _whole(lib)
    asyncio.run(service.MemoryLibrary(lib.cfg).refresh())
    assert len(list((lib.root / ".git").glob("agent-harness-cut-off-*"))) == 1  # not again


@pytest.mark.parametrize("refreshed", [0, 1, 2])
@pytest.mark.parametrize("when", ["asking", "writing"])
def test_a_really_killed_copy_is_made_again_also_after_refreshes_by_an_older_version(tmp_path, when, refreshed):
    lib, seed = _new(tmp_path)
    _really_killed_copy(lib, when)
    for n in range(refreshed):
        _old_refresh(lib)
        (seed / OWN).write_text("# A\n" if n else "# A, in between\n")
        _push_upstream(seed, f"b{n}.md")
    if refreshed == 1:
        (seed / OWN).write_text("# A\n")
        _push_upstream(seed, "b1.md")
    asyncio.run(lib.refresh())
    _whole(lib)
    _push_upstream(seed, "last.md")
    asyncio.run(lib.refresh(force=True))
    assert lib.refresh_state == "ok" and (lib.root / "categories/projects/last.md").exists()


def test_a_save_after_a_first_copy_that_was_cut_off_succeeds(tmp_path, monkeypatch):
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t"), monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@t")
    lib, _ = _new(tmp_path)
    _killed_copy(lib.root)
    asyncio.run(lib.owner_write(*SECOND))
    _saved(lib, "# Second\n")


def test_a_first_copy_that_took_too_long_is_made_again(tmp_path, monkeypatch):
    lib, _ = _new(tmp_path)
    asked = []

    def too_long(args):
        asked.append(args)
        if len(asked) == 1:
            Path(args[-1]).parent.mkdir(exist_ok=True)
            _killed_copy(Path(args[-1]))
            return 124, "", "[timed out after 300s]"
        return None

    _on_git(monkeypatch, clone=too_long)
    with contextlib.suppress(service.ToolError):  # where nothing is left of the folder
        asyncio.run(lib.refresh())
    assert lib.refresh_state == "failed" and "timed out" in lib.refresh_error
    asyncio.run(lib.refresh(force=True))
    _whole(lib)


@pytest.mark.parametrize("side", ["before", "after"])
@pytest.mark.parametrize("how", ["cancelled", "ended"])
def test_a_first_copy_cut_off_by_a_cancel_or_a_hard_end_is_made_again(tmp_path, monkeypatch, how, side):
    lib, _ = _new(tmp_path)
    if how == "ended":
        again = _ended(lib, "clone", side, "refresh")
    else:
        async def cut():
            with monkeypatch.context() as patch:
                await _cancelled(lib.refresh(), _hold(patch, "clone", side))
        asyncio.run(cut())
        again = lib
    asyncio.run(again.refresh())
    _whole(again)


@pytest.mark.parametrize("moment", ["read-tree", "checkout-index", "update-index"])
@pytest.mark.parametrize("side", ["before", "after"])
def test_a_first_copy_cut_off_while_its_files_are_written_is_completed(tmp_path, monkeypatch, moment, side):
    lib, _ = _new(tmp_path)
    again = _ended(lib, moment, side, "refresh")
    ran = _on_git(monkeypatch)
    asyncio.run(again.refresh())
    _whole(again)
    assert "clone" not in ran


def test_a_first_copy_whose_files_can_not_be_written_is_completed_later(tmp_path, monkeypatch):
    """Files that are missing for that reason are not taken for ones that the owner deleted."""
    lib, _ = _new(tmp_path)
    with monkeypatch.context() as patch:
        _on_git(patch, **{"checkout-index": lambda _args: (128, "", "No space left on device")})
        asyncio.run(lib.refresh())
    assert lib.refresh_state == "failed" and "No space left" in lib.refresh_error
    asyncio.run(lib.refresh(force=True))
    _whole(lib)


@pytest.mark.parametrize("swapped", [False, True], ids=["before the old one is away", "after"])
def test_a_first_copy_cut_off_while_it_is_moved_in_is_completed(tmp_path, monkeypatch, swapped):
    lib, _ = _new(tmp_path)
    _killed_copy(lib.root)
    (lib.root / ".git" / "mine.txt").write_text("mine")
    real, moved = os.rename, []

    def rename(old, new):
        if Path(old).name == ".git":
            moved.append(1)
            if len(moved) == 1 + swapped:
                raise KeyboardInterrupt
        real(old, new)
    with monkeypatch.context() as patch:
        patch.setattr(os, "rename", rename)
        with pytest.raises(KeyboardInterrupt):
            asyncio.run(lib.refresh())
    again = service.MemoryLibrary(lib.cfg)
    asyncio.run(again.refresh())
    _whole(again)
    assert [p.read_text() for p in (lib.root / ".git").rglob("mine.txt")] == ["mine"]


OWN_WORK = {
    "a file beside .git": lambda root: (root / "mine.txt").write_text("mine"),
    "a hook": lambda root: (root / ".git/hooks/post-commit").write_text("mine"),
    "a file in .git": lambda root: (root / ".git/mine.txt").write_text("mine"),
    "a staged file": lambda root: ((root / "mine.txt").write_text("mine"), _git_out(root, "add", "mine.txt")),
    "a commit": lambda root: ((root / "mine.txt").write_text("mine"), _git_out(root, "add", "mine.txt"), _git_out(
        root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "mine")),
}


@pytest.mark.parametrize("work", OWN_WORK)
def test_work_of_the_owner_in_a_cut_off_copy_is_never_lost(tmp_path, work):
    """What is in the folder stays there and is reported; a `.git` that is replaced is kept inside the new one."""
    lib, _ = _new(tmp_path)
    _killed_copy(lib.root)
    (lib.root / ".git" / "hooks").mkdir(exist_ok=True)
    OWN_WORK[work](lib.root)
    for _ in range(2):
        asyncio.run(lib.refresh(force=True))
        inside = [p for p in (lib.root / ".git").rglob("*") if p.is_file() and p.read_bytes() == b"mine"]
        if work in ("a hook", "a file in .git"):
            assert lib.refresh_state == "ok" and len(inside) == 1
        else:
            assert lib.refresh_state in ("dirty", "failed") and lib.refresh_error
            assert (lib.root / "mine.txt").read_text() == "mine"
            assert str(tmp_path) not in _error(lib.owner_write(*SECOND))
    if work == "a commit":
        assert _git_out(lib.root, "log", "-1", "--format=%s") == "mine"


@pytest.mark.parametrize("text", ["# A\nmine\n", "# mine"])
def test_an_edit_of_the_owner_in_a_copy_that_an_older_version_pulled_into_is_kept(tmp_path, text):
    lib, seed = _new(tmp_path)
    _really_killed_copy(lib, "asking")
    _old_refresh(lib)
    (lib.root / OWN).parent.mkdir(parents=True, exist_ok=True)
    (lib.root / OWN).write_text(text)
    for _ in range(2):
        asyncio.run(lib.refresh(force=True))
        assert lib.refresh_state == "dirty" and lib.changed_paths == [OWN] and (lib.root / OWN).read_text() == text


def test_a_complete_folder_is_not_cloned_again(tmp_path, monkeypatch):
    lib, _, note = _ready(tmp_path)
    note.write_text("# A\nmine\n")
    ran = _on_git(monkeypatch)
    asyncio.run(lib.refresh(force=True))
    assert lib.refresh_state == "dirty" and "clone" not in ran and note.read_text() == "# A\nmine\n"


def test_an_empty_library_is_cloned_once(tmp_path, monkeypatch):
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t"), monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@t")
    lib, _ = _new(tmp_path)
    lib.cfg.repo = str(tmp_path / "empty.git")
    _git_out(tmp_path, "init", "-q", "--bare", "-b", "main", lib.cfg.repo)
    ran = _on_git(monkeypatch)
    for _ in range(3):
        asyncio.run(lib.refresh(force=True))
        assert lib.refresh_state == "ok"
        asyncio.run(service.MemoryLibrary(lib.cfg).refresh(force=True))
    assert ran.count("clone") == 1
    asyncio.run(lib.owner_write(*SECOND))
    _saved(lib, "# Second\n")


def test_a_copy_that_an_older_version_cut_off_while_its_files_were_written_is_completed(tmp_path):
    """As a `git clone` straight into the folder leaves it when it is killed while it writes files; the remote moved on."""
    lib, seed = _new(tmp_path)
    (seed / OWN).write_text("# A, first version\n")
    _push_upstream(seed)
    _git_out(tmp_path, "clone", "-q", lib.cfg.repo, str(lib.root))
    (seed / OWN).write_text("# A\n")
    _push_upstream(seed, "c.md")
    (lib.root / ".git" / "index").rename(lib.root / ".git" / "index.lock")
    (lib.root / "categories/projects/b.md").write_text("#")
    (lib.root / "mine.txt").write_text("mine")
    asyncio.run(lib.refresh(force=True))
    assert lib.refresh_state == "dirty" and lib.changed_paths == ["mine.txt"]
    (lib.root / "mine.txt").unlink()
    asyncio.run(lib.refresh(force=True))
    _whole(lib)
    assert (lib.root / "categories/projects/b.md").read_text() == "# B\n"


def test_a_folder_without_a_clone_that_holds_files_is_left_alone(tmp_path, monkeypatch):
    lib, _ = _new(tmp_path)
    lib.root.mkdir()
    (lib.root / "mine.txt").write_text("mine")
    asyncio.run(lib.refresh(force=True))
    assert lib.refresh_state == "failed" and lib.refresh_error and [p.name for p in lib.root.iterdir()] == ["mine.txt"]


def test_a_file_put_into_the_folder_during_the_first_copy_is_kept(tmp_path, monkeypatch):
    lib, _ = _new(tmp_path)

    def meanwhile(_args):
        (lib.root / OWN).parent.mkdir(parents=True)
        (lib.root / OWN).write_text("mine")
    with monkeypatch.context() as patch:
        _on_git(patch, clone=meanwhile)
        with contextlib.suppress(service.ToolError):
            asyncio.run(lib.refresh())
    assert lib.refresh_state in ("dirty", "failed") and (lib.root / OWN).read_text() == "mine"


@pytest.mark.parametrize("state", ["nothing yet", "cut off"])
@pytest.mark.parametrize("parent", ["of another device", "that can not be written"])
def test_a_first_copy_is_made_where_nothing_can_be_moved_in_from_outside(tmp_path, monkeypatch, state, parent):
    """The library's folder is a mounted disk, or lies in a folder of somebody else, as in a container."""
    lib, _ = _new(tmp_path)
    lib.root = tmp_path / "top" / "library"
    lib.root.mkdir(parents=True)
    if state == "cut off":
        _killed_copy(lib.root)
    inode = lib.root.stat().st_ino
    real = os.rename

    def rename(old, new):
        if lib.root in Path(new).parents and lib.root not in Path(old).parents or Path(new) == lib.root:
            raise OSError(18, "Invalid cross-device link")
        real(old, new)
    monkeypatch.setattr(os, "rename", rename)
    if parent != "of another device":
        lib.root.parent.chmod(0o555)
    try:
        asyncio.run(lib.refresh())
        _whole(lib)
    finally:
        lib.root.parent.chmod(0o755)
    assert lib.root.stat().st_ino == inode


def test_what_an_earlier_first_copy_left_is_removed_by_its_name_and_no_link_is_followed(tmp_path):
    lib, _ = _new(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "kept.txt").write_text("x")
    left = lib.root / ".agent-harness-copy"
    (left / "new" / ".git").mkdir(parents=True)
    with contextlib.suppress(OSError):  # a host that makes no symbolic links
        (left / "new" / "link").symlink_to(outside, target_is_directory=True)
    asyncio.run(lib.refresh())
    _whole(lib)
    assert (outside / "kept.txt").read_text() == "x"


# ---------------------------------------------------------------------------------------------------------- two at once

def test_two_servers_can_save_and_refresh_at_once(tmp_path):
    lib, seed, _ = _ready(tmp_path)
    one, two = (service.MemoryLibrary(lib.cfg) for _ in range(2))

    async def check():
        for n in range(4):
            await asyncio.gather(one.owner_write(REL, f"# One {n}\n", f"one {n}"), two.refresh(force=True),
                                 two.owner_write(REL, f"# Two {n}\n", f"two {n}"), one.refresh(force=True))
            assert one.refresh_state == two.refresh_state == "ok", (one.refresh_error, two.refresh_error)
    asyncio.run(check())
    subjects = _git_out(lib.root, "-C", lib.cfg.repo, "log", "--format=%s", "main").split("\n")
    assert sorted(subjects) == sorted(["one", *(f"{who} {n}" for who in ("one", "two") for n in range(4))])
    _saved(lib, (lib.root / REL).read_text())


def test_a_folder_that_another_server_holds_is_waited_for(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "FOLDER_WAIT", 0.3, raising=False)
    lib, _, _ = _ready(tmp_path)
    lib.cfg.categories = ["projects"]
    let_go = service.leftovers.hold_folder(lib.root)
    assert "another process is at work" in _error(lib.owner_write(*PROFILE))
    lib.cfg.refresh_minutes = 0
    assert OWN in asyncio.run(lib.call("memory_index", {}))  # reads go on
    assert lib.refresh_state == "failed" and not (lib.root / REL).exists()
    let_go()
    asyncio.run(lib.owner_write(*SECOND))
    _saved(lib, "# Second\n")


def test_two_servers_that_start_at_once_make_one_copy(tmp_path, monkeypatch):
    lib, _ = _new(tmp_path)
    _killed_copy(lib.root)
    one, two = (service.MemoryLibrary(lib.cfg) for _ in range(2))
    ran = _on_git(monkeypatch)

    async def check():
        await asyncio.gather(one.refresh(), two.refresh())
    asyncio.run(check())
    _whole(one), _whole(two)
    assert ran.count("clone") == 1
