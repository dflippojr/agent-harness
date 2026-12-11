"""What a session changed in its workspace, for the diff viewer.

Git repositories in the workspace (the root or up to two levels down) are diffed against the commit the branch
started from (its upstream), so both commits the agent made and uncommitted edits show, including untracked files. Files outside any repository are listed without a diff: there's nothing to compare against.
"""

from __future__ import annotations

from pathlib import Path

from .projects import GitError, git
from .review_comments import parse_diff

MAX_DIFF_CHARS = 400_000
MAX_SCAN_COMMITS = 1_000
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"  # the parent of a root commit
SKIP = {".git", "__pycache__", ".pytest_cache", "node_modules", ".venv"}


def _git(repo: Path, *args: str, strict: bool = False) -> str:
    # Isolated host Git: workspace config/hooks/filters must not run. See harness.projects.
    return git(repo, *args, timeout=60, check=strict).out


def find_repos(root: Path, depth: int = 2) -> list[Path]:
    if (root / ".git").exists():
        return [root]
    found: list[Path] = []
    if depth == 0:
        return found
    try:
        children = sorted(p for p in root.iterdir() if p.is_dir() and p.name not in SKIP)
    except OSError:
        return found
    for child in children:
        found += find_repos(child, depth - 1)
    return found


def _status_files(repo: Path, strict: bool = False) -> list[dict]:
    # -z: paths come raw, never C-quoted (a quoted name would not resolve for the untracked-file diff).
    entries = iter(_git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all", strict=strict).split("\0"))
    files = []
    for entry in entries:
        if not entry:
            continue
        code, path = entry[:2], entry[3:]
        if "R" in code or "C" in code:
            next(entries, None)  # a rename or copy is followed by its source path
        files.append({"path": path, "status": code.strip() or "?"})
    return files


def _base_commit(repo: Path, workspace: Path, base_commit: str | None) -> str:
    # Compare against where the branch started (its upstream), so commits the agent made show up too.
    base = base_commit if base_commit and repo == workspace else ""
    for ref in () if base else ("@{upstream}", "origin/HEAD"):
        base = _git(repo, "merge-base", "HEAD", ref).strip()
        if base:
            break
    return base or _git(repo, "rev-parse", "--verify", "-q", "HEAD").strip()


def _repo_diff(repo: Path, base: str, untracked: list[str], strict: bool = False) -> str:
    diff = _git(repo, "diff", base, "--text", "--no-color", "--no-ext-diff", "--no-textconv", strict=strict) if base else ""
    for path in untracked:
        # Git for Windows maps /dev/null for --no-index too.
        result = git(repo, "diff", "--no-index", "--text", "--no-color", "--no-ext-diff", "--no-textconv",
                     "--", "/dev/null", path, timeout=60, check=False)
        if strict and result.code not in (0, 1):
            raise GitError("could not read an untracked file for the secret scan")
        diff += result.out
    return diff


def commit_diffs(repo: Path, base: str, strict: bool = False, head: str = "HEAD") -> list[dict]:
    """Each commit in base..head, oldest first, with its own diff against its first parent: what a push sends."""
    out = []
    for sha in _git(repo, "rev-list", "--reverse", f"{base}..{head}", strict=strict).split() if base else ():
        parent = _git(repo, "rev-parse", "--verify", "-q", f"{sha}^").strip() or EMPTY_TREE
        out.append({"sha": sha, "diff": _git(repo, "diff", parent, sha, "--text", "--no-color", "--no-ext-diff",
                                             "--no-textconv", strict=strict)})
    return out


def published(repo: Path, commit: str, tips: list[str]) -> bool:
    """Whether `commit` is at or before one of `tips` (remote-tracking refs, pushed heads): already on the remote,
    so rewriting it would need a force-push. A pushed head that no longer resolves counts as covering it."""
    for tip in tips:
        if not _git(repo, "rev-parse", "--verify", "-q", f"{tip}^{{commit}}").strip():
            if tip.startswith("refs/"):
                continue  # no such remote branch
            return True
        if git(repo, "merge-base", "--is-ancestor", commit, tip, timeout=60, check=False).code == 0:
            return True
    return False


def repo_diffs(workspace: Path, base_commit: str | None = None, *, strict: bool = False,
               net: bool = False) -> list[dict]:
    """Each repository's full (untruncated) diff from its base to the working tree, untracked files included,
    and each commit since the base with its own diff (`commits`). With `net` (a Merge's gate), also the diff from
    the base to the head commit (`net`) where it differs from the working-tree diff."""
    workspace = workspace.resolve()
    out = []
    for repo in find_repos(workspace):
        files = _status_files(repo, strict)
        # Show untracked files in the diff too, without staging anything for real.
        untracked = [f["path"] for f in files if f["status"] == "??" and "__pycache__/" not in f["path"]]
        base = _base_commit(repo, workspace, base_commit)
        if strict:
            _git(repo, "rev-parse", "--verify", f"{base}^{{commit}}", strict=True)
        # The head is resolved once; every history read below uses that commit.
        head = _git(repo, "rev-parse", "--verify", "-q", "HEAD", strict=strict).strip()
        diff = _repo_diff(repo, base, untracked, strict)
        entry = {"repo": repo, "path": repo.relative_to(workspace).as_posix() or ".", "files": files,
                 "base": base, "diff": diff, "head": head,
                 "commits": commit_diffs(repo, base, strict, head or "HEAD"),
                 "branch": _git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip(),
                 "subjects": _git(repo, "log", "--oneline", "--no-color", f"{base}..{head or 'HEAD'}").splitlines()
                 if base else []}
        squashed = _net_diff(repo, base, head, strict) if net else diff
        if squashed != diff:  # the head's tree differs from the working tree: Merge scans what it squashes too
            entry["net"] = squashed
        out.append(entry)
    return out


def _net_diff(repo: Path, base: str, head: str, strict: bool = False) -> str:
    """The diff from `base` to the commit `head`, tree to tree: what a squash merge of `head` applies."""
    if not base or not head:
        return ""
    return _git(repo, "diff", base, head, "--text", "--no-color", "--no-ext-diff", "--no-textconv", strict=strict)


def workspace_changes(workspace: Path, base_commit: str | None = None, scan=None) -> dict:
    """`base_commit` is where a git project's session branch started; it applies to the repo at the root.

    `scan(diffs) -> (public result, [diff per repo])` is the secret scan (issue #263): it sees the full diffs and
    returns them with flagged values masked, before truncation and parsing."""
    diffs = repo_diffs(workspace, base_commit)
    return changes_from_diffs(diffs, scan)


def changes_from_diffs(diffs: list[dict], scan=None) -> dict:
    """Render the same snapshot locally or from a runner, masking before parsing."""
    secret = None
    if scan is not None:
        secret, masked = scan(diffs)
        for d, text in zip(diffs, masked, strict=False):
            d["diff"] = text
    repos = []
    budget = MAX_DIFF_CHARS
    for d in diffs:
        base, diff = d["base"], d["diff"]
        truncated = len(diff) > budget
        diff = diff[:max(0, budget)]
        budget -= len(diff)
        repos.append({"path": d["path"], "branch": d["branch"], "files": d["files"], "diff": diff,
                      "truncated": truncated, "base": base[:12], "head": d["head"][:12],
                      "parsed": parse_diff(diff),
                      "commits": d["subjects"]})
    return {"repos": repos} if secret is None else {"repos": repos, "secret_scan": secret}
