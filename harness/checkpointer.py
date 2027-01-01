"""Checkpoint service (#261): take after a mutating turn, rewind, and fork. Policy lives here; git lives in
`checkpoints.py`. Every method blocks on git, so callers run it in a thread; the bus publishes to asyncio queues,
so methods return their event payloads and the caller emits them on the event loop."""

from __future__ import annotations

import logging
import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import projects, storage
from .checkpoints import (CAP, TURN_RUN_KEYS, UNSETTLED, Plan, Store, eligible, end_open_state, files_of, git_state,
                          head_and_branch, named_in_index, put_git_state, put_open_state, ref_name, reset_branch)
from .projects import GitError, Refusal, git_could_not, several, tell

log = logging.getLogger("harness.checkpointer")
RECLAIM_EVERY = 10


def _clip(parts: list[str], limit: int) -> str:
    text = "\n".join(parts)
    return text if len(text) <= limit else "…" + text[-limit:]


def context_summary(context: list[dict], limit: int = 6000) -> str:
    """`Checkpointer.summary` from a local session's saved context, which (unlike its event log) still holds what a
    fork inherited from its own parent (#664)."""
    parts = []
    for message in context:
        content = message.get("content")
        if message.get("role") in ("user", "assistant") and isinstance(content, str) and content.strip():
            parts.append(f"{'User' if message['role'] == 'user' else 'Agent'}: {content.strip()}")
    return _clip(parts, limit)


@dataclass
class Restored:
    """A rewind whose files are restored but not yet recorded: `saved` is the checkpoint's (context, run fields);
    `plan` (its `current` is held from `reclaim`) and `before` are what takes the files, branch and index back."""
    sid: str
    saved: tuple[list, dict]
    store: Store
    workspace: Path
    plan: Plan
    before: dict | None


class Checkpointer:
    def __init__(self, cfg, db, bus):
        self.cfg, self.db, self.bus = cfg, db, bus
        self._unreclaimed: dict[str, int] = {}      # checkpoints taken per session since its last reclaim
        # Sessions with a rewind that got as far as its hold, after which it changes the workspace, and that isn't over;
        # also one that the last daemon left. So that is known when the store can't be read afterwards.
        self.begun: set[str] = set()

    def store(self, s: dict) -> Store:
        from .principal import session_user_id
        return Store(storage.checkpoints_dir(self.cfg, session_user_id(s), s.get("app_id") or "") / s["id"])

    # take -------------------------------------------------------------------------------------------------------
    def take(self, sid: str, only_if_changed: bool = False, stats: dict | None = None,
             at: tuple[dict, int] | None = None) -> dict | None:
        """Checkpoint the session's workspace now. Returns the "checkpoint" event payload (`turn`, or `status`
        "skipped" and a `reason`), or None when there was nothing to record. Never raises: a checkpoint is a
        convenience and must not fail the turn it describes, so any failure leaves the turn not checkpointed, with
        nothing of it kept (row, ref, context or objects). `stats`, when given, is filled with the trace span's
        attributes: `turn`, `files`, `bytes`, and a `skipped` code (never the reason text, which can hold paths).
        `at` is the (session row, last event seq) the checkpoint is of, when the caller took them earlier than this
        call runs: the model context and the log position are those of the turn, not of whatever ran since."""
        stats = {} if stats is None else stats
        made: dict = {}
        try:
            return self._take(sid, only_if_changed, stats, made, at)
        except Exception as e:      # noqa: BLE001 (the contract above: git, disk and database errors alike)
            log.warning("checkpoint %s/%s failed: %s", sid, stats.get("turn"), e,
                        exc_info=not isinstance(e, (GitError, OSError, subprocess.SubprocessError)))
            self._discard(sid, made)
            stats["skipped"] = "snapshot_failed"
            return self._skipped(sid, f"the snapshot failed ({projects.shown(e)})")

    def _take(self, sid: str, only_if_changed: bool, stats: dict, made: dict,
              at: tuple[dict, int] | None = None) -> dict | None:
        """`take`, raising on failure; `made` tracks what exists so far for `_discard`."""
        s, event_seq = at if at else (self.db.sessions.get_session(sid), None)
        if s is None or not eligible(s):
            stats["skipped"] = "ineligible"
            return None
        store, workspace = self.store(s), Path(s["workspace"])
        turn = int(s.get("turn_seq") or 0) + 1
        stats["turn"] = turn
        made.update(store=store, turn=turn)
        head, branch = head_and_branch(workspace)
        unless = self._last_tree(store, sid) if only_if_changed else ""
        made["sha"] = sha = store.snapshot(workspace, sid, turn, head, branch, publish=False, unless_tree=unless)
        stats.update(files=store.files, bytes=store.bytes)
        if not sha:                                         # the same files as the last checkpoint: nothing written
            stats["skipped"] = "unchanged"
            return None
        context = store.pack_context(s["context"], s["run"])
        # Quota is decided before anything existing is touched: a skipped snapshot leaves every checkpoint,
        # including the rewound-past ones a later rewind can still redo (one may share this turn's number).
        if not self._room_for(s, store, sha, len(context)):
            store.reclaim()                                 # drops the unnamed snapshot's objects
            stats["skipped"] = "over_quota"
            return self._skipped(sid, "the account is over its disk quota")
        # All or nothing: the new ref and context are staged under temporary names, then named over any rewound-past
        # checkpoint of this turn, which is set aside rather than overwritten. Until the record commits, a failure
        # puts back every existing checkpoint (row, ref, context) as it was; after it, nothing can undo the turn.
        made["staged"] = True
        store.stage(sid, turn, sha, context)
        made["published"] = set()
        store.publish(sid, turn, sha, made["published"])
        stale = [c["turn"] for c in self.db.sessions.checkpoints(sid, hidden=True)]   # rewound past: replaced now
        capped = self.db.for_session(sid).write(self._record, sid, turn, sha, head, branch, stale, event_seq)
        self._tidy(s, store, sid, turn, [t for t in stale + capped if t != turn], only_if_changed)
        return {"turn": turn, "head": head[:12]}

    def _tidy(self, s: dict, store: Store, sid: str, turn: int, superseded: list[int],
              run_end: bool = False) -> None:
        """After the record commits: delete what it superseded and keep within quota. Best effort, never raising,
        and never undoing the new turn: a failure here only costs disk. Reclaiming (reflog expiry and gc, about
        0.25 s) is deferred to every `RECLAIM_EVERY`th checkpoint and the end of a run, off the per-turn path."""
        try:
            store.drop_replaced(sid, turn)
            store.delete(sid, superseded)
            self._unreclaimed[sid] = self._unreclaimed.get(sid, 0) + 1
            if run_end or self._unreclaimed[sid] >= RECLAIM_EVERY:
                store.reclaim()
                self._unreclaimed.pop(sid, None)
            if not self._within_quota(s, store, sid, turn):     # the account grew meanwhile; its quota check refuses writes
                log.warning("checkpoint %s/%s kept although the account is still over its quota", sid, turn)
        except Exception as e:      # noqa: BLE001 (the turn is recorded; what is left costs disk, not correctness)
            log.warning("checkpoint %s/%s kept, but tidying after it failed: %s", sid, turn, e,
                        exc_info=not isinstance(e, (GitError, OSError, subprocess.SubprocessError)))

    def _discard(self, sid: str, made: dict) -> None:
        """Remove what a failed `_take` left behind, before its record committed: the staged names, and whatever
        `publish` did (putting back a rewound-past checkpoint it set aside). Unnamed objects are pruned."""
        store = made.get("store")
        if store is None:
            return
        try:
            if made.get("staged"):
                store.unpublish(sid, made["turn"], made.get("published", set()))
            if made.get("sha"):
                store.reclaim()
        except Exception as e:      # noqa: BLE001 (best effort: what is left costs disk, not correctness of take)
            log.error("could not clean up the failed checkpoint %s/%s: %s", sid, made.get("turn"), e)

    @staticmethod
    def _skipped(sid: str, reason: str) -> dict:
        log.info("checkpoint for %s skipped: %s", sid, reason)
        return {"status": "skipped", "reason": reason}

    def _last_tree(self, store: Store, sid: str) -> str:
        """The tree of the session's latest checkpoint; "" when there is none (or git cannot tell)."""
        known = self.db.sessions.checkpoints(sid, hidden=None)
        return store.tree_of_commit(known[-1]["sha"]) if known else ""

    def _record(self, sid: str, turn: int, sha: str, head: str, branch: str, stale: list[int],
                event_seq: int | None = None) -> list[int]:
        """One transaction (pass to `db.write`): the new checkpoint replaces the rewound-past ones and the oldest
        beyond the cap. Returns the capped turns; the caller deletes their refs once this has committed."""
        self.db.sessions.delete_checkpoints(sid, stale)
        self.db.sessions.add_checkpoint(sid, turn, sha, head, branch, event_seq)
        self.db.sessions.update_session(sid, turn_seq=turn)
        visible = self.db.sessions.checkpoints(sid, hidden=False)
        capped = [c["turn"] for c in visible[:max(0, len(visible) - CAP)]]
        self.db.sessions.delete_checkpoints(sid, capped)
        return capped

    def _quota(self, s: dict) -> tuple[str, int] | None:
        """(account, limit) for a member's session; None for the owner, who is only measured."""
        from .principal import OWNER_USER_ID, session_user_id
        uid = session_user_id(s)
        account = self.db.accounts.account_by_id(uid) if uid != OWNER_USER_ID else None
        return None if account is None else (uid, int(account["disk_quota_bytes"]))

    def _room_for(self, s: dict, store: Store, sha: str, context_bytes: int) -> bool:
        """Whether the new snapshot may be kept: the account is under quota now, or would be with this session's
        other checkpoints pruned and only the new one stored. Deletes nothing."""
        from .fileops import dir_size
        from .storage import account_usage_bytes
        quota = self._quota(s)
        if quota is None:
            return True
        uid, limit = quota
        used = account_usage_bytes(self.cfg, uid)
        return used < limit or used - dir_size(store.base) + store.size_of(sha) + context_bytes < limit

    def _within_quota(self, s: dict, store: Store, sid: str, keep: int) -> bool:
        """Members are capped; the owner is only measured. Prune this session's oldest checkpoints to make room,
        and report False when even that would not fit."""
        from .fileops import dir_size
        from .storage import account_usage_bytes
        quota = self._quota(s)
        if quota is None:
            return True
        uid, limit = quota
        used = account_usage_bytes(self.cfg, uid)
        if used >= limit:
            store.reclaim()         # unreachable objects count as used until reclaimed, and reclaiming is deferred
            used = account_usage_bytes(self.cfg, uid)
        if used < limit:
            return True
        if used - dir_size(store.base) >= limit:    # even an empty store would not fit
            return False
        for c in self.db.sessions.checkpoints(sid, hidden=None):
            if c["turn"] == keep:
                continue
            store.delete(sid, [c["turn"]])
            self.db.sessions.delete_checkpoints(sid, [c["turn"]])
            store.reclaim()
            if account_usage_bytes(self.cfg, uid) < limit:
                return True
        return account_usage_bytes(self.cfg, uid) < limit

    # rewind -----------------------------------------------------------------------------------------------------
    @staticmethod
    def _git_backed(session: dict, ckpt: dict) -> bool:
        """A git project's session (it has a branch) or a checkpoint recorded at a commit: from the database
        records, which the agent can't change."""
        return bool(session.get("branch") or ckpt.get("head"))

    def refuse_host_git_fork(self, parent: dict, turn: int) -> None:
        """Refuse on Windows (`projects.require_host_git`) a fork that would clone the parent's git workspace, so
        the caller refuses before it allocates the fork's workspace."""
        if self._git_backed(parent, self.checkpoint(parent["id"], turn)):
            projects.require_host_git()

    def checkpoint(self, sid: str, turn: int) -> dict:
        for c in self.db.sessions.checkpoints(sid, hidden=None):
            if c["turn"] == turn:
                return c
        raise Refusal(f"session {sid} has no checkpoint {turn}", 404)

    def restore(self, sid: str, turn: int) -> Restored:
        """Restore the workspace to a checkpoint and return the model context and run fields saved with it;
        `commit_rewind` then records the rewind, and the caller ends it with `release`, or with `undo_rewind`
        if the record fails. The caller has checked that the session is idle and local.

        All or nothing: a rewind that would remove a file that git ignores, or take away the rule that names it, is refused
        first. Every file the restore must remove or replace is probed, and a step that still
        fails puts the branch, index and files, ignored ones too, back as they were before raising (409, naming the files)."""
        s = self.db.sessions.get_session(sid)
        ckpt = self.checkpoint(sid, turn)
        store, workspace = self.store(s), Path(s["workspace"])
        # Decided from the records, not from the workspace, which the agent can change while this runs: a git
        # session refuses before anything is planned or probed, and a scratch one never reaches host git.
        git_backed = self._git_backed(s, ckpt)
        if git_backed:
            projects.require_host_git()
        host_git = git_backed or not projects._REFUSE_HOST_GIT
        if s.get("branch") and not ckpt["head"] and os.path.lexists(workspace / ".git"):
            # The files would go back and the branch wouldn't: its next commit would undo what the branch has since.
            raise Refusal(f"nothing was rewound: no commit is recorded with checkpoint {turn}, so the branch can't go "
                          "back with the files. Rewind to another checkpoint", 409)
        saved = store.load_turn(turn)
        with tempfile.TemporaryDirectory(prefix="harness-ckpt-") as tmp:
            tracked = named_in_index(workspace) if host_git else set()
            commit = files_of(workspace, ckpt["head"]) if host_git and ckpt["head"] else {}
            plan = store.plan(workspace, ckpt["sha"], Path(tmp), tracked, commit)
            locked = store.busy(workspace, plan)
            if locked:
                raise Refusal("nothing was rewound: files another program has open (close them and retry): "
                              + several(locked, "; "), 409)
            before = git_state(workspace, ckpt["branch"]) if host_git else None
            store.hold(sid, plan.current)
            self.begun.add(sid)
            try:
                end_open_state(workspace, before)
                reset_branch(workspace, ckpt["head"], ckpt["branch"])
                failures = store.restore(workspace, ckpt["sha"], plan)
                if failures:
                    raise Refusal(several(failures, "; "), 409)
            except (GitError, OSError, subprocess.SubprocessError) as e:
                status = e.status if isinstance(e, GitError) and e.status != 500 else 409
                error, undone = self._undo(sid, store, workspace, plan, before, e, status)
                if undone:                  # else it stays held, so the next start finds the session unsettled
                    store.release(sid)
                    self.begun.discard(sid)
                raise error from e
        return Restored(sid, saved, store, workspace, plan, before)

    def undo_rewind(self, done: Restored, error: Exception) -> tuple[GitError, bool]:
        """After `restore`, when its rewind could not be recorded: put the workspace back as it was before and
        release it. Returns the error to raise and whether the workspace was put back; if it was not, it stays held
        until the caller has marked the session unsettled and calls `release`."""
        error, undone = self._undo(done.sid, done.store, done.workspace, done.plan, done.before, error, 500)
        if undone:
            self.release(done)
        return error, undone

    def release(self, done: Restored) -> None:
        """End a rewind that is recorded or marked unsettled: the workspace as it was before may now be reclaimed."""
        done.store.release(done.sid)
        self.begun.discard(done.sid)

    def unfinished_rewinds(self, roots: list[Path] | None = None) -> tuple[list[tuple[dict, Store]], list[str]]:
        """The sessions whose last rewind never reached its `release` (the daemon ended first), each with its store;
        and the ids of those for which that could not be told. For start-up, before anything can rewind, or for the
        checkpoint folders `roots` alone."""
        found, unread = [], []
        for root in storage.checkpoint_roots(self.cfg) if roots is None else roots:
            try:
                bases = sorted(root.iterdir()) if root.is_dir() else []
            except Exception:       # noqa: BLE001 (one folder that cannot be listed must not hide the others)
                log.exception("could not look for unfinished rewinds in %s", root)
                continue
            for base in bases:
                try:
                    store = Store(base)
                    if store.holds(base.name):
                        self.begun.add(base.name)
                        s = self.db.sessions.get_session(base.name)
                        if s is not None and self.store(s).base == base:
                            found.append((s, store))
                except Exception:   # noqa: BLE001 (nor must one session: the caller refuses its sends)
                    log.exception("could not look for an unfinished rewind of %s", base.name)
                    unread.append(base.name)        # a store's folder is named for its session
        return found, unread

    def matches_conversation(self, s: dict) -> bool:
        """Whether the workspace is exactly the checkpoint the recorded conversation is at: its files, HEAD and
        branch. So it is after a rewind that was recorded, or one that changed nothing. False when that cannot be
        told."""
        workspace = Path(s["workspace"])
        try:
            ckpt = self.checkpoint(s["id"], int(s.get("turn_seq") or 0))
            with tempfile.TemporaryDirectory(prefix="harness-ckpt-") as tmp:
                plan = self.store(s).plan(workspace, ckpt["sha"], Path(tmp))
            return plan.current == plan.tree and head_and_branch(workspace) == (ckpt["head"], ckpt["branch"])
        except (GitError, OSError, subprocess.SubprocessError) as e:
            log.warning("could not compare the workspace of %s with its last checkpoint: %s", s["id"], e)
            return False

    @staticmethod
    def _undo(sid: str, store: Store, workspace: Path, plan: Plan, before: dict | None, error: Exception,
              status: int) -> tuple[GitError, bool]:
        """Put the workspace back as it was before a failed rewind; returns the error to raise and whether the
        workspace was put back. The files are, also when the branch, HEAD or the index can't be. A merge that was open is
        opened again last, and only once all the rest is back: a commit on it says that the files have main's work."""
        failures, said = [], tell(f"the rewind of {sid} failed", error)
        try:
            put_git_state(workspace, before)
        except (GitError, OSError, subprocess.SubprocessError) as e:
            failures.append(tell(f"the undo of a rewind of {sid} failed", e))
        try:
            failures += store.restore(workspace, plan.current, plan.back())
            if not failures:
                put_open_state(workspace, before)
        except (GitError, OSError, subprocess.SubprocessError) as e:
            failures.append(tell(f"the undo of a rewind of {sid} failed", e))
        if failures:
            log.error("rewind of %s failed and could not be undone: %s; %s", sid, error, failures)
            return Refusal(f"the rewind failed ({said}) and the workspace could not be put back "
                           f"({several(failures, '; ')})", 500), False
        return Refusal(f"nothing was rewound: {said}", status), True

    def commit_rewind(self, sid: str, turn: int, saved: tuple[list, dict]) -> None:
        """One transaction (pass to `db.write`/`awrite`): put back the context and run fields `restore` returned,
        show exactly the checkpoints up to `turn` (a redo shows the ones an earlier rewind hid), and mark the
        event log. The log itself keeps the full history."""
        ckpt = self.checkpoint(sid, turn)
        context, carried = saved
        self.db.sessions.unset_run(sid, *TURN_RUN_KEYS, UNSETTLED)
        self.db.sessions.patch_run(sid, **carried)
        self.db.sessions.update_session(sid, context=context, inbox=[], turn_seq=turn, review="", review_detail="", answer="",
                               stop_reason="")
        self.db.sessions.show_checkpoints_through(sid, turn)
        self.bus.emit(sid, "rewound", {"turn": turn, "head": ckpt["head"][:12]})

    # fork -------------------------------------------------------------------------------------------------------
    def prepare_fork(self, parent: dict, turn: int, new_sid: str, workspace: Path) -> dict:
        """Build the fork's workspace at a checkpoint and import the checkpoint into the fork's own store, so it
        outlives pruning of the parent. Returns the git fields for the new session row."""
        self.refuse_host_git_fork(parent, turn)  # before the workspace below is made
        ckpt = self.checkpoint(parent["id"], turn)
        clone = bool(ckpt["head"]) and (Path(parent["workspace"]) / ".git").exists()
        source = self.store(parent)
        git_fields: dict = {}
        workspace.mkdir(parents=True, exist_ok=True)
        if clone:
            git_fields = self._fork_clone(parent, ckpt, new_sid, workspace)
        fork = Store(source.base.parent / new_sid)
        fork.import_from(source, ckpt["sha"], ref_name(new_sid, turn))
        failures = fork.restore(workspace, ckpt["sha"])
        if failures:
            raise Refusal("could not rebuild the workspace at that checkpoint: " + several(failures, "; "), 500)
        if clone:
            try:
                self._compare_content(workspace)
            except (GitError, OSError, subprocess.SubprocessError) as e:    # the files are right already
                log.warning("could not read the index of the fork %s again: %s", new_sid, e)
        return git_fields

    @staticmethod
    def _compare_content(workspace: Path) -> None:
        """The checkout of a fork ran no filter, so its index has the size of a filtered file (Git LFS) as it is in the
        commit, and git takes the checkpoint's file for changed. A new index compares the content. If a filter fails
        then, the index stays as it was."""
        if not projects._uncommitted(workspace):
            return
        with projects.isolated_git_dir(workspace, projects._isolate_env(), keep_on_error=False) as (flags, env, _tmp):
            projects._run([*flags, "read-tree", "HEAD"], env=env)
            done = projects._run([*flags, "update-index", "-q", "--refresh"], env=env, check=False)
            if done.code > 1:       # 1: some files have changed
                raise git_could_not("could not read the index again", done)

    @staticmethod
    def _fork_clone(parent: dict, ckpt: dict, new_sid: str, workspace: Path) -> dict:
        projects.require_host_git()  # before git init writes the fork's workspace
        parent_ws = Path(parent["workspace"])
        projects.git(parent_ws, "cat-file", "-e", f"{ckpt['head']}^{{commit}}", read_only=True)
        # The owner's own hooks and templates are for their repositories, not for an agent's.
        no_hooks = f"core.hooksPath={os.devnull}"
        projects._run(["-c", no_hooks, "init", "-q", "--template=", "-b", "main", str(workspace)],
                      env=projects._isolate_env())
        projects.git(workspace, "config", "core.autocrlf", "false")
        branch = projects.branch_name(new_sid)
        # A push, not a fetch: a fetch would start a git in the parent's workspace that goes by its own git folder.
        # Git gives the receiving side none of the settings of this one. A shallow parent makes a shallow fork.
        receive = f"git -c {no_hooks} -c receive.shallowUpdate=true receive-pack"
        projects.git(parent_ws, "push", "-q", "--no-verify", "--no-follow-tags", f"--receive-pack={receive}", "--",
                     str(workspace), f"{ckpt['head']}:{projects.branch_ref(branch)}", timeout=900, read_only=True)
        projects.git(workspace, "checkout", "-q", branch)
        cfg = workspace / ".git" / "config"
        for key, value in (("user.name", projects.AGENT_NAME), ("user.email", projects.AGENT_EMAIL)):
            projects.git(None, "config", "--file", str(cfg), key, value)
        return {"branch": branch, "base_branch": parent.get("base_branch", ""),
                "base_commit": parent.get("base_commit", "")}

    def summary(self, parent: dict, turn: int, limit: int = 6000) -> str:
        """A digest of the parent's transcript up to the checkpoint, for hosted sessions whose CLI state cannot
        be forked. Built from the event log; no model call. From the session's latest checkpoint it runs to the end of
        the log: a hosted run is checkpointed at its end only if its files changed, so a later follow-up that changed
        none (answered, or never answered because the run hit its limit, #664) is still of that checkpoint's files.
        A skipped snapshot since means the files did change, so then it stops at the checkpoint."""
        ckpt = self.checkpoint(parent["id"], turn)
        events = self.db.sessions.events(parent["id"])
        visible = self.db.sessions.checkpoints(parent["id"])
        later = [e for e in events if e["seq"] > ckpt["event_seq"]]
        to_end = bool(visible) and visible[-1]["turn"] == turn and not any(
            e["type"] == "checkpoint" and e["data"].get("status") == "skipped" for e in later)
        parts: list[str] = []
        for e in events:
            if e["seq"] > ckpt["event_seq"] and not to_end:
                break
            d = e["data"]
            if e["type"] == "user_message" and d.get("content"):
                parts.append(f"User: {str(d['content']).strip()}")
            elif e["type"] == "assistant" and str(d.get("content") or "").strip():
                parts.append(f"Agent: {str(d['content']).strip()}")
        return _clip(parts, limit)
