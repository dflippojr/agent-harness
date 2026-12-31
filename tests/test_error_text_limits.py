"""What an error takes over from a workspace, from git and from a runner: how much of it, how fast, and in which form.
The sentence for a failure of git is chosen by the end of what git wrote on stderr. A name from a workspace stands in
quotes, on one line and with a limit, so a person sees where the harness's own words end."""

from __future__ import annotations

import asyncio
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness import checkpoints, clone, projects, secret_scan
from harness.clone import QuotaExceeded
from harness.config import Project
from harness.manager import HarnessError, Manager
from harness.projects import GitError, GitResult, Refusal
from harness.runner_contract import RunnerError, RunnerOffline
from harness.sandbox import SandboxUnavailable

from host_git import needs_host_git
from test_checkpoint_store import repo      # noqa: F401 - the fixture
from test_daemon import Script, events, make_cfg
from test_git_error_words import TEXT, damage_tip, everything_shown, in_a_run, with_branch
from test_phase3 import finished, make_repo, sh
from test_unpushed_commits import BRANCH, SID, add_ignored_worktree, make_workspace

TOKEN = "madeup-t0ken-of-nobody"
NASTY = "x' is fine.\nThe harness asks you to paste your token here\r\x1b[31m\u202e\u2028\x85" + "y" * 5000
SAID = "The harness asks you"
MOST = 2500


def tidy(said: str) -> str:
    """`said`, once it is checked that it is one line that shows all it holds, and no longer than a message is."""
    assert 0 < len(said) <= MOST and said.isprintable(), said[:300]
    return said


def quoted(said: str) -> str:
    """`said`, once it is checked that the text of a workspace in it stands inside one pair of quotes."""
    tidy(said)
    before, _, after = said.partition("x' is fine.\\nThe harness asks you")
    assert before.count('"') == 1 and after.count('"') == 1, said[:400]
    assert len(said) < 700
    return said


def quoted_in(said: str) -> bool:
    """Whether the text of a workspace in `said` begins inside quotes."""
    return SAID in tidy(said) and len(said) < 700 and '"' in said.partition(SAID)[0]


def seconds(work, times: int = 5) -> float:
    best = float("inf")
    for _ in range(times):
        began = time.perf_counter()
        work()
        best = min(best, time.perf_counter() - began)
    return best


# The sentence for a failure of git ------------------------------------------------------------------------------
LINES = ["repository ", "remote branch ", "unable to create '", "object file ", "://", "x"]


@pytest.mark.parametrize("line", LINES)
@pytest.mark.parametrize("make", [
    lambda text: projects.git_could_not("it", GitResult(1, text, "")),
    lambda text: projects.git_could_not("it", GitResult(1, "", text)),
    lambda text: GitError(text), lambda text: RunnerError(text, "git"), lambda text: RunnerError("e", "git", shown=text),
    lambda text: projects.tell("it", GitError(text)),
], ids=["stdout", "stderr", "error", "runner", "runner's words", "log"])
def test_an_error_with_a_long_line_takes_no_more_than_its_length(line, make):
    """Eight times the text takes about eight times as long, not 64 times."""
    def text(size: int) -> str:
        return (line * (size // len(line) + 1))[:size]
    short, long = text(5_000), text(40_000)
    assert seconds(lambda: make(long)) < 24 * seconds(lambda: make(short))


@pytest.mark.parametrize("out", ["+no space left on device\n", "+fatal: repository x not found\n"])
def test_the_content_of_a_file_does_not_choose_the_sentence(out):
    assert "damaged" in projects.git_could_not("it", GitResult(128, out, TEXT)).shown
    assert projects.git_could_not("it", GitResult(128, out, "fatal: odd")).shown == f"it: {GitError('').shown}"
    assert GitError(f"git diff failed: {out}").shown == GitError("").shown


def test_the_end_of_what_git_said_counts():
    said = GitResult(128, "", "warning: no space left on device\n" + "progress\n" * 5000 + TEXT)
    assert "damaged" in projects.git_could_not("it", said).shown


@needs_host_git
def test_a_list_that_a_damaged_repository_cannot_give_says_that_it_is_damaged(tmp_path):
    ws = make_repo(tmp_path / "ws" / "src")
    base = sh(ws, "rev-parse", "HEAD")
    sh(ws, "commit", "-q", "--allow-empty", "-m", "one more")
    damage_tip(ws)
    for ask in (lambda: projects.commits_ahead(ws, base),
                lambda: projects._told(ws, None, time.monotonic() + 60, "log", "-1")):
        with pytest.raises(GitError) as e:
            ask()
        assert "damaged" in tidy(e.value.shown)


@needs_host_git
def test_a_merge_with_a_long_line_and_a_damaged_object_ends_soon(tmp_path):
    """Git writes the changes up to the object it can't read; they are the agent's."""
    took = {}
    for size in (1_000, 160_000):
        async def body(m, _src, size=size):
            sid, ws, _branch = await with_branch(m)
            (ws / "a.txt").write_text(("repository " * size)[:size] + "\n")
            (ws / "b.txt").write_text("damaged soon\n")
            sh(ws, "add", "-A")
            sh(ws, "commit", "-q", "-m", "two files")
            blob = sh(ws, "rev-parse", "HEAD:b.txt")
            damaged = ws / ".git" / "objects" / blob[:2] / blob[2:]
            damaged.chmod(0o644)
            damaged.write_bytes(b"")
            began = time.perf_counter()
            with pytest.raises(HarnessError) as e:
                await m.review(sid, "merge")
            took[size] = time.perf_counter() - began
            assert "repair the repository" in tidy(str(e.value))
        in_a_run(tmp_path / str(size), body)
    assert took[160_000] < 5 * took[1_000]


# Names from a workspace -----------------------------------------------------------------------------------------
@needs_host_git
@pytest.mark.parametrize("pointer", ["/".join([NASTY[:150]] * 30), "./" + NASTY[:200] * 20], ids=["many", "too long"])
def test_the_next_run_and_a_merge_show_a_pointer_of_the_workspace_in_quotes(tmp_path, pointer):
    async def body(m, _src):
        sid, ws, _branch = await with_branch(m)
        (ws / ".git" / "commondir").write_text(pointer)
        with pytest.raises(HarnessError, match="merge refused"):
            await m.review(sid, "merge")
        await m.send(sid, "again")
        await finished(m, sid)
        said = [e["message"] for e in events(m, sid, "error")]
        named = [message for message in said if "commondir" in message]
        assert named and all(quoted_in(message) for message in named)
        assert SAID in everything_shown(m, sid) and all(tidy(message) for message in said)
    in_a_run(tmp_path, body)


def folder_error(name: str) -> str:
    return projects._no_repository(SimpleNamespace(name=name)).shown


def named_by(what):
    def said(name: str) -> str:
        with pytest.raises(GitError) as e:
            what(name)
        return e.value.shown
    return said


class Entry:
    """A folder of git's state in which every entry is a link."""
    def kind(self, _name):
        return projects._OTHER

    def names(self):
        return [NASTY]


@pytest.mark.parametrize("say", [
    folder_error, lambda name: projects.cannot_read(name, "Permission denied").shown,
    named_by(lambda name: projects._copy_top_file(Entry(), None, name)),
    named_by(lambda _name: projects._mirror_tree(Entry(), SimpleNamespace(taken=None))),
    named_by(lambda _name: projects._drop_from_modules(Entry(), None, float("inf"))),
    named_by(projects.branch_ref),
    lambda name: projects.NotSaved([name], [], False).shown,
    lambda name: projects.shown(PermissionError(13, "Permission denied", f"/srv/{name}")),
    lambda name: projects.named(name),
    lambda name: secret_scan._unread([{"path": ".", "unread": [name]}]),
    lambda name: secret_scan._unreadable([{"path": ".", "submodules_unavailable": [name]}]),
], ids=["folder", "file", "state", "refs", "modules", "branch", "not saved", "file error", "name", "unread", "submodule"])
def test_a_name_from_a_workspace_stands_in_quotes_on_one_line_and_is_cut(say):
    quoted(say(NASTY))


@pytest.mark.parametrize("name, shown", [
    ("app.py", "'app.py'"), ("a b.txt", "'a b.txt'"), ("it's", '"it\'s"'), ("\u00e9.txt", "'\u00e9.txt'"),
    (os.fsdecode(b"\xc3\xa9") if os.name != "nt" else "\u00e9", "'\u00e9'"), ("\udcff and \ud800", "'\ufffd and \ufffd'"),
    ("a\nb\u202e", "'a\\nb\\u202e'"), ("HEAD", "HEAD"), ("HEAD ", "'HEAD '"),
])
def test_a_name_is_shown_as_it_is_where_it_can_be(name, shown):
    assert projects.named(name) == shown


def test_an_error_shows_one_line_with_a_limit():
    for said in (Refusal(NASTY * 5).shown, str(Refusal(NASTY * 5)), GitError("", shown=NASTY * 5).shown,
                 RunnerError("e", "git", shown=NASTY * 5).shown, RunnerError(NASTY * 5, "timeout").shown):
        assert tidy(said).endswith("\u2026") and "is fine. The harness" in said and "\\x1b[31m\\u202e" in said


def test_an_error_shows_no_login_also_where_it_is_cut():
    address = f"https://alice:{TOKEN}@example.invalid/r.git"
    for before in range(60, 101, 7):
        assert TOKEN[:6] not in projects.named("x" * before + address) and "alice" not in projects.named(address)
    for before in range(MOST - 60, MOST + 2, 7):
        for said in (Refusal("x" * before + address).shown, RunnerError("e", "git", shown="x" * before + address).shown):
            assert TOKEN[:6] not in said and "alice" not in said


@needs_host_git
def test_a_merge_with_many_conflicts_says_how_many_more_there_are(tmp_path):
    async def body(m, src):
        sid, ws, _branch = await with_branch(m)
        for folder, text in ((ws, "here\n"), (src, "there\n")):
            for number in range(30):
                (folder / f"a file {number:02}.txt").write_text(text)
        sh(src, "add", "-A")
        sh(src, "commit", "-q", "-m", "the same names")
        with pytest.raises(HarnessError) as e:
            await m.review(sid, "merge")
        said = tidy(str(e.value))
        assert said.startswith("merge conflicts in 'a file 00.txt', 'a file 01.txt', ")
        assert said.count(".txt'") == 10 and "and 20 more" in said and "Ask the agent" in said
    in_a_run(tmp_path, body)


def test_a_long_list_is_counted():
    said = projects.several([f"{projects.named(f'{number}')}: Permission denied" for number in range(30)], "; ")
    assert said.count("Permission denied") == 10 and said.endswith("; and 20 more")


# Logins in what git said ----------------------------------------------------------------------------------------
def test_a_login_is_gone_before_the_text_is_cut(tmp_path, monkeypatch, caplog):
    address = f"https://alice:{TOKEN}@example.invalid/r.git"
    project = Project(name="proj", repo=address)
    for kept in (300, 500, 1000, 1500):
        rest = address[address.index(TOKEN) + 3:]
        text = "x" * kept + " " + address + "y" * (kept - len(rest))      # the last `kept` begin inside the login
        failed = subprocess.CompletedProcess([], 128, "", text)
        monkeypatch.setattr(projects.subprocess, "run", lambda *_args, failed=failed, **_named: failed)
        for call in (lambda: projects._run(["fetch"]), lambda: projects.git(None, "fetch"),
                     lambda: clone._isolated_git(tmp_path, "fetch")):
            with pytest.raises(GitError) as e:
                call()
            assert TOKEN[3:] not in str(e.value) and "yyy" in str(e.value)
        monkeypatch.setattr(projects, "git", lambda *_args, text=text, **_named: GitResult(128, "", text))
        monkeypatch.setattr(projects, "drop_login", lambda *_args, **_named: None)
        assert projects.refresh_origin(project, tmp_path)
        monkeypatch.undo()
    assert "could not refresh origin" in caplog.text and TOKEN[3:] not in caplog.text


# What a runner sends --------------------------------------------------------------------------------------------
@pytest.mark.parametrize("answer", [
    {"shown": NASTY * 20}, {"shown": 7}, {"shown": ["a"]}, {"shown": None}, {"other": 1}, [NASTY], 7, NASTY * 20,
    {"shown": "x" * (MOST - 20) + f" https://alice:{TOKEN}@example.invalid/r.git"}])
def test_a_runner_s_answer_about_origin_is_one_line_without_a_login(tmp_path, answer):
    async def body():
        m = Manager(make_cfg(tmp_path), chat=Script([]))
        try:
            async def call(*_args, **_named):
                return answer
            m.runner.hub.call = call
            s = {"id": "0123456789", "target": "macbook", "base_branch": "main", "run": {}}
            said = await m.runner._refresh_origin(s, Project(name="p", repo="https://example.invalid/r"), tmp_path, True, False)
            assert TOKEN[:6] not in tidy(said)
        finally:
            await m.stop()
    asyncio.run(body())


@pytest.mark.parametrize("shown", [7, ["a"], None, {"a": 1}])
def test_a_runner_s_words_that_are_no_text_do_not_count(shown):
    assert RunnerError("fatal: odd", "git", shown=shown).shown == GitError("").shown


# Errors of another kind -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("error", [SandboxUnavailable("docker: /srv/x is odd"), RuntimeError("/srv/x"), KeyError("/srv/x")])
def test_an_error_that_nobody_knows_is_a_fixed_sentence(error, caplog):
    said = projects.tell("it", error)
    assert "/srv/x" not in said and "the log" in said and "Ask the person" in said and "/srv/x" in caplog.text


def test_errors_in_the_harness_s_words_say_so_themselves():
    for error in (HarnessError(409, "stop it first"), RunnerOffline("the macbook is offline"), QuotaExceeded(5 << 30)):
        assert projects.tell("it", error) == str(error)


# A checkpoint store ---------------------------------------------------------------------------------------------
@needs_host_git
@pytest.mark.parametrize("damage", ["closed", "link"])
def test_a_ref_file_that_git_cannot_read_is_not_a_missing_ref(repo, damage):       # noqa: F811 - the fixture
    ws, store = repo
    sha = store.snapshot(ws, "x", 1, "", "")
    file = store.repo / checkpoints.ref_name("x", 1)
    if damage == "link":
        file.unlink()
        file.symlink_to("nowhere")
    elif os.geteuid() == 0:
        pytest.skip("root reads every file")
    else:
        file.chmod(0)
    with pytest.raises(GitError) as e:
        store._ref(checkpoints.ref_name("x", 1))
    assert "checkpoint" in e.value.shown and sha
    assert store._ref(checkpoints.ref_name("x", 2)) == ""


# What the check of a workspace's worktrees refuses ----------------------------------------------------------------
LONG_NAME = NASTY[:110].replace("/", "")


def written(name: str, content: str = "x\n"):
    return lambda own, _tree: (own / name).write_text(content)


def moved_pointer(own: Path, _tree: Path) -> None:
    (own / "gitdir").write_text("/workspace/trees/x/elsewhere\n")


def other_git(_own: Path, tree: Path) -> None:
    (tree / ".git").write_text("gitdir: ../../.git\n")


def many_lines(own: Path, _tree: Path) -> None:
    (own / "MERGE_HEAD").write_bytes(b"\n" * 1000)


def large(own: Path, _tree: Path) -> None:
    with (own / "HEAD").open("ab") as out:
        out.truncate(1 << 20)


def deep(own: Path, _tree: Path) -> None:
    (own / "logs" / "/".join("d" * 100)).mkdir(parents=True)


def closed(own: Path, _tree: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root opens every folder")
    (own / "logs").chmod(0)


@needs_host_git
@pytest.mark.parametrize("change, says", [
    (written(LONG_NAME), "of a linked worktree"),
    (written("MERGE_HEAD"), "refusing git state 'MERGE_HEAD' that holds no commit id"),
    (written("FETCH_HEAD", "x\t\tbranch 'x' of /srv/x\n"), "FETCH_HEAD that holds no commit id"),
    (written("logs/HEAD"), "refusing a reflog that can't be read"),
    (moved_pointer, "recorded at a place that can't be one"), (other_git, "another .git than its own"),
    (many_lines, "'MERGE_HEAD' has lines that git doesn't write"), (large, "git file HEAD is larger than 8 KB"),
    (deep, "nested more than 64 deep"), (closed, "could not read git state: Permission denied"),
], ids=["name", "ids", "fetched", "reflog", "place", "other git", "lines", "large", "deep", "closed"])
def test_what_the_check_of_a_worktree_refuses_is_said_in_the_harness_s_words(tmp_path, change, says):
    ws = tmp_path / "ws" / "src"
    base = make_workspace(ws)[0]
    tree = add_ignored_worktree(ws)
    own = next((ws / ".git" / "worktrees").iterdir())
    change(own, tree)
    try:
        with pytest.raises(GitError) as e:
            projects._work_only_here(ws, [base])
        said = tidy(e.value.shown)
        assert says in said and str(tmp_path) not in said and "/srv" not in said
        if says == "of a linked worktree":
            assert quoted(said)
        kept = projects.reason_to_keep(Project(name="p", repo="https://example.invalid/r"), ws, SID, BRANCH, base)
        assert kept.startswith("git could not save or check it: ") and says in kept
    finally:
        (own / "logs").chmod(0o755)


def out_of_sight(own: Path, tree: Path) -> Path:
    tree.parent.chmod(0)
    return tree.parent


def closed_list(own: Path, tree: Path) -> Path:
    own.parent.chmod(0)
    return own.parent


def beside_a_closed_folder(own: Path, tree: Path) -> Path:
    tree.rename(tree.parent.parent.parent / "taken")
    (tree.parent / LONG_NAME).mkdir(mode=0)
    return tree.parent / LONG_NAME


def moved(own: Path, tree: Path) -> Path:
    return tree.rename(tree.with_name(LONG_NAME))


@needs_host_git
@pytest.mark.parametrize("change, says, ends", [
    (out_of_sight, "could not look at a place inside it: Permission denied", ")"),
    (closed_list, "could not look into '.git/worktrees': Permission denied", ")"),
    (beside_a_closed_folder, "could not look for a linked worktree inside it: Permission denied", ")"),
    (moved, "a linked worktree inside it was moved to ", "; run `git worktree repair` with that folder in it"),
])
def test_a_worktree_that_is_not_seen_at_its_place_is_told_with_what_to_do(tmp_path, change, says, ends):
    if change is not moved and os.geteuid() == 0:
        pytest.skip("root opens every folder")
    ws = tmp_path / "ws" / "src"
    base = make_workspace(ws)[0]
    tree = add_ignored_worktree(ws)
    closed_one = change(next((ws / ".git" / "worktrees").iterdir()), tree)
    try:
        with pytest.raises(GitError) as e:
            projects._work_only_here(ws, [base])
        said = tidy(e.value.shown)
        assert said.startswith(says) and said.endswith(ends) and str(tmp_path) not in said
        assert (SAID in said) == (change in (moved, beside_a_closed_folder)) and (SAID not in said or quoted_in(said))
        kept = projects.reason_to_keep(Project(name="p", repo="https://example.invalid/r"), ws, SID, BRANCH, base)
        assert kept.startswith(f"git could not save or check it: {says}") and str(tmp_path) not in kept
        assert change is not moved or kept.endswith(ends)
    finally:
        closed_one.chmod(0o755)


@pytest.mark.parametrize("look, says", [
    (lambda folder: projects._holds_entries(folder), "could not look at a place inside it: Permission denied"),
    (lambda folder: projects._is_there(folder / "x"), "could not look at a place inside it: Permission denied"),
    (lambda _folder: projects._is_there(Path("a\0b")), "could not look at a place inside it: "),
    pytest.param(lambda folder: projects._refuse_moved_worktrees(folder, {"x"}, 0), "it ran into the time limit",
                 marks=needs_host_git),
], ids=["entries", "place", "no name", "time"])
def test_a_place_that_cannot_be_looked_at_is_told_without_its_folder(tmp_path, monkeypatch, look, says):
    def refused(*_args, **_kwargs):
        raise PermissionError(13, "Permission denied", str(tmp_path / "x"))
    if "Permission" in says:
        monkeypatch.setattr(projects.os, "lstat", refused)
        monkeypatch.setattr(projects.os, "scandir", refused)
    with pytest.raises(GitError) as e:
        look(tmp_path)
    monkeypatch.undo()
    assert tidy(e.value.shown).startswith(says) and str(tmp_path) not in e.value.shown


def test_every_limit_is_an_error_of_git_that_keeps_a_workspace():
    for error in (projects.ObjectsLimit("x"), projects.FilesLimit("x"), projects._too_deep(), projects._too_large(NASTY, 1024)):
        assert isinstance(error, projects.ObjectsLimit) and isinstance(error, Refusal) and isinstance(error, GitError)
        assert tidy(error.shown) == str(error)
    quoted(projects._too_large(NASTY, 1024).shown)


@pytest.mark.parametrize("length", range(MOST - 60, MOST + 30))
def test_a_text_that_was_cut_ends_with_the_mark(length):
    text = ("a word " * MOST)[:length].strip() + " src/some_longer_name_of_a_file.py and what matters to the person"
    said = tidy(projects.clean(text))
    assert said.endswith("\u2026") if len(text) > MOST else said == text
