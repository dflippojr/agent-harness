"""Changes and the secret scan read UTF-16 and UTF-32 text files (with a byte order mark) as decoded text."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from harness import secret_scan
from harness.changes import repo_diffs, workspace_changes
from harness.manager import HarnessError, Manager

from test_phase3 import edit_steps, finished, make_repo, project_cfg, sh
from test_secret_scan import KEY
from host_git import needs_host_git

ENCODINGS = {"le": (b"\xff\xfe", "utf-16-le"), "be": (b"\xfe\xff", "utf-16-be"),
             "32le": (b"\xff\xfe\x00\x00", "utf-32-le"), "32be": (b"\x00\x00\xfe\xff", "utf-32-be")}
SECRET_LINE = f"aws = '{KEY}'"


def utf16(lines: list[str], order: str, newline: str = "\n") -> bytes:
    bom, codec = ENCODINGS[order]
    return bom + "".join(line + newline for line in lines).encode(codec)


def scan(tools: Path, diffs: list[dict], salt: str = "utf16") -> dict:
    return secret_scan.Scanner(tools).scan(diffs, salt)


def masking_scan(tools: Path, salt: str = "utf16"):
    scanner = secret_scan.Scanner(tools)

    def run(diffs: list[dict]) -> tuple[dict, list[str]]:
        result = scanner.scan(diffs, salt)
        masked = [secret_scan.redact(d["diff"], i, result["findings"]) for i, d in enumerate(diffs)]
        return secret_scan.public(result), masked
    return run


def found(result: dict) -> list[tuple]:
    return [(f["file"], f["line"], f["rule"], "commit" in f) for f in result["findings"]]


@pytest.mark.parametrize("order", ["le", "be"])
@pytest.mark.parametrize("source", ["worktree", "untracked", "commit"])
@needs_host_git
def test_utf16_file_is_scanned_at_its_decoded_line(gitleaks_tools, tmp_path, order, source):
    repo = make_repo(tmp_path / "ws")
    notes = repo / "notes.txt"
    if source != "untracked":
        notes.write_bytes(utf16(["alpha", "beta"], order))
        sh(repo, "add", ".")
        sh(repo, "commit", "-qm", "notes")
    base = sh(repo, "rev-parse", "HEAD")
    notes.write_bytes(utf16(["alpha", "beta", SECRET_LINE], order))
    if source == "commit":
        sh(repo, "commit", "-qam", "add a line")
        notes.write_bytes(utf16(["alpha", "beta"], order))
        sh(repo, "commit", "-qam", "take it out again")
    for strict in (False, True):
        diffs = repo_diffs(repo, base, strict=strict)
        result = scan(gitleaks_tools, diffs)
        assert result["status"] == "ok"
        assert found(result) == [("notes.txt", 3, "aws-access-token", source == "commit")]


@pytest.mark.parametrize("order", ["le", "be"])
@needs_host_git
def test_changes_show_decoded_utf16_text_with_values_masked(gitleaks_tools, tmp_path, order):
    repo = make_repo(tmp_path / "ws")
    notes = repo / "notes.txt"
    notes.write_bytes(utf16(["alpha", "beta", "gamma"], order, "\r\n"))
    sh(repo, "add", ".")
    sh(repo, "commit", "-qm", "notes")
    base = sh(repo, "rev-parse", "HEAD")
    notes.write_bytes(utf16(["alpha", "beta changed", "gamma", SECRET_LINE], order, "\r\n"))
    data = workspace_changes(repo, base, masking_scan(gitleaks_tools))
    [r] = data["repos"]
    assert KEY not in r["diff"] and "\x00" not in r["diff"]
    assert "\n alpha\n-beta\n+beta changed\n gamma\n" in r["diff"]  # CRLF shows as LF, as for UTF-8 files
    assert f"+aws = '[secret {KEY[:2]}…{KEY[-2:]}]'" in r["diff"]
    assert [ln["new"] for f in r["parsed"] for ln in f["lines"] if ln["kind"] == "add"] == [2, 4]
    assert [(f["file"], f["line"]) for f in data["secret_scan"]["findings"]] == [("notes.txt", 4)]


@needs_host_git
def test_clean_utf16_change_reports_only_its_changed_lines(gitleaks_tools, tmp_path):
    repo = make_repo(tmp_path / "ws")
    notes = repo / "notes.txt"
    lines = [f"line {n}" for n in range(1, 21)]
    notes.write_bytes(utf16(lines, "le"))
    sh(repo, "add", ".")
    sh(repo, "commit", "-qm", "notes")
    base = sh(repo, "rev-parse", "HEAD")
    notes.write_bytes(utf16([*lines[:10], "inserted", *lines[10:]], "le"))
    [d] = repo_diffs(repo, base, strict=True)
    assert "+inserted\n" in d["diff"]
    assert [ln for ln in d["diff"].split("\n") if ln.startswith("+") and not ln.startswith("+++")] == ["+inserted"]
    assert "@@ -8,6 +8,7 @@" in d["diff"]  # decoded line numbers
    result = scan(gitleaks_tools, [d])
    assert result["status"] == "ok" and result["findings"] == []


@pytest.mark.parametrize("content", ["odd length", "unpaired surrogate"])
@needs_host_git
def test_undecodable_utf16_file_is_scanned_raw_and_named(gitleaks_tools, tmp_path, content):
    repo = make_repo(tmp_path / "ws")
    base = sh(repo, "rev-parse", "HEAD")
    raw = b"\xff\xfe" + f"{SECRET_LINE}\n".encode()
    raw = raw + (b"" if len(raw) % 2 else b"x") if content == "odd length" else raw + b"\x00\xd8\n\x00"
    (repo / "bad.txt").write_bytes(raw)
    diffs = repo_diffs(repo, base, strict=True)
    result = scan(gitleaks_tools, diffs)
    assert result["status"] == "ok"
    assert found(result) == [("bad.txt", 1, "aws-access-token", False)]
    assert result["undecoded"] == [{"repo": ".", "file": "bad.txt"}]


@needs_host_git
def test_bom_before_plain_text_is_still_scanned_as_written(gitleaks_tools, tmp_path):
    repo = make_repo(tmp_path / "ws")
    base = sh(repo, "rev-parse", "HEAD")
    raw = b"\xff\xfe" + f"{SECRET_LINE}\n".encode()
    raw += b"" if len(raw) % 2 == 0 else b"\n"  # decodes as UTF-16, to other characters
    (repo / "odd.txt").write_bytes(raw)
    diffs = repo_diffs(repo, base, strict=True)
    result = scan(gitleaks_tools, diffs)
    assert [(f["file"], f["rule"]) for f in result["findings"]] == [("odd.txt", "aws-access-token")]


@needs_host_git
def test_working_tree_encoding_file_is_scanned_once(gitleaks_tools, tmp_path):
    repo = make_repo(tmp_path / "ws")
    (repo / ".gitattributes").write_text("*.txt text working-tree-encoding=UTF-16LE eol=lf\n")
    sh(repo, "add", ".")
    sh(repo, "commit", "-qm", "attributes")
    notes = repo / "notes.txt"
    notes.write_bytes("alpha\n".encode("utf-16-le"))
    sh(repo, "add", ".")
    sh(repo, "commit", "-qm", "notes")
    base = sh(repo, "rev-parse", "HEAD")
    notes.write_bytes(f"alpha\n{SECRET_LINE}\n".encode("utf-16-le"))
    sh(repo, "commit", "-qam", "add a line")
    diffs = repo_diffs(repo, base, strict=True)
    result = scan(gitleaks_tools, diffs)
    assert found(result) == [("notes.txt", 2, "aws-access-token", False)]
    assert "undecoded" not in result or result["undecoded"] == []


def broken(order: str, content: str) -> bytes:
    """UTF-16 text holding SECRET_LINE that does not decode strictly: one stray byte at the end, or an unpaired
    surrogate on a line of its own before it."""
    codec = ENCODINGS[order][1]
    if content == "odd length":
        return utf16(["alpha", SECRET_LINE], order) + b"\x00"
    lone = b"\x00\xd8" if order == "le" else b"\xd8\x00"
    return utf16(["alpha"], order) + lone + "\n".encode(codec) + f"{SECRET_LINE}\n".encode(codec)


@pytest.mark.parametrize("order", ["le", "be"])
@pytest.mark.parametrize("content,line", [("odd length", 2), ("unpaired surrogate", 3)])
@needs_host_git
def test_utf16_file_that_does_not_decode_is_still_scanned_as_text(gitleaks_tools, tmp_path, order, content, line):
    repo = make_repo(tmp_path / "ws")
    base = sh(repo, "rev-parse", "HEAD")
    (repo / "notes.txt").write_bytes(broken(order, content))
    for strict in (False, True):
        result = scan(gitleaks_tools, repo_diffs(repo, base, strict=strict))
        assert found(result) == [("notes.txt", line, "aws-access-token", False)]
        assert result["undecoded"] == [{"repo": ".", "file": "notes.txt"}]


@needs_host_git
def test_utf16_file_that_does_not_decode_blocks_push_and_merge(tmp_path):
    src = make_repo(tmp_path / "src")
    cfg = project_cfg(tmp_path, str(src))

    async def body():
        m = Manager(cfg, chat=edit_steps())
        await m.start(maintenance=False)
        s = await finished(m, m.create("bump", project="proj")["id"])
        (Path(s["workspace"]) / "notes.txt").write_bytes(utf16(["alpha", "beta"], "le") + b"\x00")
        for action in ("merge", "push"):
            with pytest.raises(HarnessError) as e:
                await m.review(s["id"], action)
            assert (e.value.status, e.value.code) == (409, "secret_scan_undecoded")
            assert "notes.txt" in str(e.value)
        assert not (src / "notes.txt").exists()  # nothing merged
        await m.stop()
    asyncio.run(body())


@pytest.mark.parametrize("order", ["32le", "32be"])
@needs_host_git
def test_utf32_file_is_shown_and_scanned_as_decoded_text(gitleaks_tools, tmp_path, order):
    repo = make_repo(tmp_path / "ws")
    notes = repo / "notes.txt"
    notes.write_bytes(utf16(["alpha", "beta"], order))
    sh(repo, "add", ".")
    sh(repo, "commit", "-qm", "notes")
    base = sh(repo, "rev-parse", "HEAD")
    notes.write_bytes(utf16(["alpha", "beta", SECRET_LINE], order))
    [d] = repo_diffs(repo, base, strict=True)
    assert "\n alpha\n beta\n+" in d["diff"] and "\x00" not in d["diff"]
    result = scan(gitleaks_tools, [d])
    assert found(result) == [("notes.txt", 3, "aws-access-token", False)]
    assert result["undecoded"] == []


@pytest.mark.parametrize("order", ["32le", "32be"])
@needs_host_git
def test_utf32_file_that_does_not_decode_is_scanned_and_named(gitleaks_tools, tmp_path, order):
    repo = make_repo(tmp_path / "ws")
    base = sh(repo, "rev-parse", "HEAD")
    (repo / "notes.txt").write_bytes(utf16(["alpha", SECRET_LINE], order) + b"\x00\x00")
    result = scan(gitleaks_tools, repo_diffs(repo, base, strict=True))
    assert found(result) == [("notes.txt", 2, "aws-access-token", False)]
    assert result["undecoded"] == [{"repo": ".", "file": "notes.txt"}]


@needs_host_git
def test_utf16_file_rewritten_as_utf8_reports_each_value_once(gitleaks_tools, tmp_path):
    repo = make_repo(tmp_path / "ws")
    notes = repo / "notes.txt"
    notes.write_bytes(utf16(["alpha"], "le"))
    sh(repo, "add", ".")
    sh(repo, "commit", "-qm", "notes")
    base = sh(repo, "rev-parse", "HEAD")
    notes.write_text(f"alpha\n{SECRET_LINE}\n")
    result = scan(gitleaks_tools, repo_diffs(repo, base, strict=True))
    assert found(result) == [("notes.txt", 2, "aws-access-token", False)]


@needs_host_git
def test_utf16_without_a_byte_order_mark_is_shown_as_written(tmp_path):
    repo = make_repo(tmp_path / "ws")
    base = sh(repo, "rev-parse", "HEAD")
    (repo / "notes.txt").write_bytes("alpha\nbeta\n".encode("utf-16-le"))
    [d] = repo_diffs(repo, base, strict=True)
    assert "+a\x00l\x00p\x00h\x00a\x00" in d["diff"]
    assert "undecoded" not in d and "raw" not in d


@needs_host_git
def test_changed_binary_file_is_not_listed_as_undecoded(gitleaks_tools, tmp_path):
    repo = make_repo(tmp_path / "ws")
    image = repo / "image.bin"
    image.write_bytes(b"\x89PNG\x00\x00data\n\xff\xfe more\x00")
    sh(repo, "add", ".")
    sh(repo, "commit", "-qm", "image")
    base = sh(repo, "rev-parse", "HEAD")
    image.write_bytes(b"\x89PNG\x00\x01data\n\xff\xfe more\x00")
    sh(repo, "commit", "-qam", "change the image")
    diffs = repo_diffs(repo, base, strict=True)
    assert "undecoded" not in diffs[0] and all("undecoded" not in c for c in diffs[0]["commits"])
    assert scan(gitleaks_tools, diffs)["undecoded"] == []


@needs_host_git
def test_changes_show_a_file_that_does_not_decode_as_text_with_values_masked(gitleaks_tools, tmp_path):
    repo = make_repo(tmp_path / "ws")
    base = sh(repo, "rev-parse", "HEAD")
    (repo / "notes.txt").write_bytes(broken("le", "odd length"))
    data = workspace_changes(repo, base, masking_scan(gitleaks_tools))
    [r] = data["repos"]
    assert "\x00" not in r["diff"] and "+alpha\n" in r["diff"]
    assert f"+aws = '[secret {KEY[:2]}…{KEY[-2:]}]'" in r["diff"]
    assert data["secret_scan"]["undecoded"] == [{"repo": ".", "file": "notes.txt"}]


@needs_host_git
def test_file_that_does_not_decode_in_the_base_and_is_fixed_in_the_session_does_not_block_merge(tmp_path):
    src = make_repo(tmp_path / "src")
    (src / "notes.txt").write_bytes(utf16(["alpha", "beta"], "le") + b"\x00")
    sh(src, "add", ".")
    sh(src, "commit", "-qm", "notes")
    cfg = project_cfg(tmp_path, str(src))

    async def body():
        m = Manager(cfg, chat=edit_steps())
        await m.start(maintenance=False)
        s = await finished(m, m.create("bump", project="proj")["id"])
        (Path(s["workspace"]) / "notes.txt").write_bytes(utf16(["alpha", "beta", "gamma"], "le"))
        assert (await m.changes(s["id"]))["secret_scan"]["undecoded"] == []
        assert (await m.review(s["id"], "merge"))["review"] == "merged"
        assert (src / "notes.txt").read_bytes() == utf16(["alpha", "beta", "gamma"], "le")
        await m.stop()
    asyncio.run(body())


@needs_host_git
def test_file_fixed_after_a_blocked_merge_no_longer_blocks_merge_but_still_blocks_push(tmp_path):
    src = make_repo(tmp_path / "src")
    cfg = project_cfg(tmp_path, str(src))

    async def body():
        m = Manager(cfg, chat=edit_steps())
        await m.start(maintenance=False)
        s = await finished(m, m.create("bump", project="proj")["id"])
        notes = Path(s["workspace"]) / "notes.txt"
        notes.write_bytes(utf16(["alpha", "beta"], "le") + b"\x00")
        with pytest.raises(HarnessError) as e:
            await m.review(s["id"], "merge")
        assert (e.value.status, e.value.code) == (409, "secret_scan_undecoded")
        notes.write_bytes(utf16(["alpha", "beta"], "le"))
        with pytest.raises(HarnessError) as e:  # the commit made for the first attempt still holds the file
            await m.review(s["id"], "push")
        assert (e.value.status, e.value.code) == (409, "secret_scan_undecoded")
        assert (await m.review(s["id"], "merge"))["review"] == "merged"
        assert (src / "notes.txt").read_bytes() == utf16(["alpha", "beta"], "le")
        await m.stop()
    asyncio.run(body())


@needs_host_git
def test_value_on_an_unchanged_line_of_a_utf16_file_rewritten_as_utf8_is_masked(gitleaks_tools, tmp_path):
    repo = make_repo(tmp_path / "ws")
    notes = repo / "notes.txt"
    lines = ["alpha", "beta", SECRET_LINE, "gamma", "delta"]
    notes.write_bytes(utf16(lines, "le"))
    sh(repo, "add", ".")
    sh(repo, "commit", "-qm", "notes")
    base = sh(repo, "rev-parse", "HEAD")
    notes.write_text("".join(f"{line}\n" for line in [*lines, "epsilon"]))
    data = workspace_changes(repo, base, masking_scan(gitleaks_tools))
    [r] = data["repos"]
    assert KEY not in r["diff"] and "+epsilon\n" in r["diff"]
    assert [(f["file"], f["line"]) for f in data["secret_scan"]["findings"]] == [("notes.txt", 3)]


@pytest.mark.parametrize("length", ["even", "odd"])
@needs_host_git
def test_bom_before_plain_text_returns_no_recoverable_value(gitleaks_tools, tmp_path, length):
    repo = make_repo(tmp_path / "ws")
    base = sh(repo, "rev-parse", "HEAD")
    raw = b"\xff\xfe" + f"{SECRET_LINE}\n".encode()
    raw += b"" if (len(raw) % 2 == 0) == (length == "even") else b"\n"
    (repo / "odd.txt").write_bytes(raw)
    data = workspace_changes(repo, base, masking_scan(gitleaks_tools))
    [r] = data["repos"]
    assert [f["file"] for f in data["secret_scan"]["findings"]] == ["odd.txt"]
    shown = [ln[1:] for ln in r["diff"].split("\n") if ln.startswith(("+", " ", "-")) and not ln.startswith("+++")]
    for line in shown:
        for codec in ("utf-16-le", "utf-16-be"):
            assert KEY not in line.encode(codec, "surrogatepass").decode("latin-1")
    assert KEY not in r["diff"]


def pem_block(seed: int = 7) -> list[str]:
    """A synthetic PEM private key: random-looking base64 lines, not a real key."""
    import random
    rng = random.Random(seed)
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    body = ["".join(rng.choice(alphabet) for _ in range(64)) for _ in range(5)]
    return ["-----BEGIN RSA PRIVATE KEY-----", *body, "-----END RSA PRIVATE KEY-----"]


@needs_host_git
def test_multiline_value_on_unchanged_lines_of_a_utf16_file_rewritten_as_utf8_is_masked(gitleaks_tools, tmp_path):
    repo = make_repo(tmp_path / "ws")
    notes = repo / "notes.txt"
    pem = pem_block()
    lines = ["key below", *pem, "one", "two"]
    notes.write_bytes(utf16(lines, "le"))
    sh(repo, "add", ".")
    sh(repo, "commit", "-qm", "notes")
    base = sh(repo, "rev-parse", "HEAD")
    notes.write_text("".join(f"{line}\n" for line in [*lines, "three"]))
    data = workspace_changes(repo, base, masking_scan(gitleaks_tools))
    [r] = data["repos"]
    assert [(f["file"], f["rule"]) for f in data["secret_scan"]["findings"]] == [("notes.txt", "private-key")]
    assert [line for line in pem if line in r["diff"]] == []
    assert r["diff"].endswith("\n+three\n")  # the appended line is still shown


def shown_lines(diff: str) -> list[str]:
    return [ln[1:] for ln in diff.split("\n") if ln[:1] in ("+", " ", "-") and not ln.startswith(("+++", "---"))]


def assert_no_key_line(diff: str, key: list[str]) -> None:
    """No line of the key is in the diff, as returned or with a shown line encoded back to UTF-16."""
    body = key[1:-1]
    assert [line for line in body if line in diff] == []
    for line in shown_lines(diff):
        for codec in ("utf-16-le", "utf-16-be"):
            back = line.encode(codec, "surrogatepass").decode("latin-1")
            assert [k for k in body if k in back] == []


@pytest.mark.parametrize("old", ["utf16 key", "plain marker line"])
@needs_host_git
def test_bom_before_a_plain_text_key_replacing_an_older_file_is_masked(gitleaks_tools, tmp_path, old):
    repo = make_repo(tmp_path / "ws")
    notes = repo / "notes.txt"
    if old == "utf16 key":
        notes.write_bytes(utf16(pem_block(1), "le"))
    else:
        notes.write_text("the key goes after -----BEGIN RSA PRIVATE KEY----- here\n")
    sh(repo, "add", ".")
    sh(repo, "commit", "-qm", "notes")
    base = sh(repo, "rev-parse", "HEAD")
    key = pem_block(2)
    raw = b"\xff\xfe" + "".join(f"{line}\n" for line in key).encode()
    notes.write_bytes(raw + (b"\n" if len(raw) % 2 else b""))
    data = workspace_changes(repo, base, masking_scan(gitleaks_tools))
    [r] = data["repos"]
    assert "private-key" in [f["rule"] for f in data["secret_scan"]["findings"]]
    assert_no_key_line(r["diff"], key)
