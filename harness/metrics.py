"""Prometheus metrics (GET /metrics), scraped by the observability stack for the "Agent Harness" dashboard.

Counters are computed from SQLite (they grow, except that a deleted session leaves them); gauges come from the live
scheduler, guard, runners, and maintenance state. Every query runs on a pooled read-only connection, so a scrape
never holds up the writer (#294). Event totals are kept per session and each scrape adds only the events since the last
one (#1176). They and the session and approval aggregates are cached for `CORE_CACHE_SECONDS`, so scrapes closer
together than that reuse one computation.
"""

from __future__ import annotations

import math
import shutil
import threading
import time
import weakref
from collections import Counter
from contextlib import contextmanager

from . import telemetry
from .manager import Manager
from .runner import ACTIVE

CORE_CACHE_SECONDS = 10.0
_core_cache: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()  # Database -> (computed_at, rows)
_core_cache_lock = threading.Lock()
_event_tallies: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()  # Database -> _EventTallies
_event_tallies_lock = threading.Lock()

STATUSES = ("queued", "running", "waiting_approval", "waiting_target", "waiting_app", "waiting_limit",
            "done", "failed", "cancelled")


def _esc(value) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def _num(value) -> str:
    value = float(value)
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    # exact, not `:g`'s six significant digits, which round a Unix timestamp to the nearest 10 s or worse (#1071)
    return str(int(value)) if value.is_integer() else repr(value)


class _Out:
    def __init__(self):
        self.lines: list[str] = []

    def metric(self, name: str, kind: str, help_: str, samples: list[tuple[dict, float]]) -> None:
        self.lines += [f"# HELP {name} {help_}", f"# TYPE {name} {kind}"]
        rendered = [(",".join(f'{k}="{_esc(v)}"' for k, v in labels.items()), value) for labels, value in samples]
        if kind == "counter":
            # Rows that SQL grouped apart can end up with the same labels (`internal_error: <text>` is cut at its colon).
            # Prometheus keeps one sample per label set and drops the others, so add them up (#1299).
            totals: dict[str, float] = {}
            for label, value in rendered:
                totals[label] = totals.get(label, 0) + value
            rendered = list(totals.items())
        for label, value in rendered:
            self.lines.append(f"{name}{{{label}}} {_num(value)}" if label else f"{name} {_num(value)}")


def _histogram_lines(out: _Out, name: str, help_: str, series: list[tuple[dict, telemetry.Histogram]]) -> None:
    out.lines += [f"# HELP {name} {help_}", f"# TYPE {name} histogram"]
    for labels, hist in series:
        cumulative, total, count = hist.snapshot()
        base = "".join(f'{k}="{_esc(v)}",' for k, v in labels.items())
        for bound, n in cumulative:
            out.lines.append(f'{name}_bucket{{{base}le="{bound:g}"}} {n}')
        out.lines.append(f'{name}_bucket{{{base}le="+Inf"}} {count}')
        suffix = "{" + base.rstrip(",") + "}" if base else ""
        out.lines.append(f"{name}_sum{suffix} {total:g}")
        out.lines.append(f"{name}_count{suffix} {count}")


def _telemetry_metrics(out: _Out) -> None:
    _histogram_lines(out, "harness_db_lock_held_seconds",
                     "Time a SQLite connection was held per outermost acquisition of its lock, by calling method.",
                     [({"method": method}, h) for method, h in telemetry.lock_held.items()])
    _histogram_lines(out, "harness_event_loop_stall_seconds",
                     "Event-loop lag: how much later than scheduled a 10 ms probe sleep woke up.",
                     [({}, telemetry.loop_stall)])


_COUNTED_KINDS = ("error", "llm_retry", "compaction", "gpu_paused", "model_waking")
_RETRY_TIERS = ("elide", "summary", "round_reset")
# Sums over `turn_metrics` events. `recomputed_tokens` counts only beside `cache_tokens`, and `elide_only_compactions`
# only beside `edit_mismatches`: a turn without the first field did not measure the second.
_TURN_SUMS = {
    "dead_end_retries": "json_extract(data, '$.dead_end_retries')",
    **{f"correlated.{tier}": f"json_extract(data, '$.compaction_correlated_retries.{tier}')" for tier in _RETRY_TIERS},
    "cache_tokens": "json_extract(data, '$.cache_tokens')",
    "recomputed_tokens": "CASE WHEN json_extract(data, '$.cache_tokens') IS NOT NULL "
                         "THEN json_extract(data, '$.recomputed_tokens') END",
    "edit_mismatches": "json_extract(data, '$.edit_mismatches')",
    "elide_only_compactions": "CASE WHEN json_extract(data, '$.edit_mismatches') IS NOT NULL "
                              "THEN json_extract(data, '$.elide_only_compactions') END",
}
# Each query yields (session_id, *key, amount) or, for the turn sums, one column per `_TURN_SUMS` name.
_TOOLS_SQL = ("SELECT session_id, json_extract(data, '$.name'), json_extract(data, '$.ok'), COUNT(*) FROM events {rows} "
              "AND type = 'tool_result' GROUP BY 1, 2, 3")
_KINDS_SQL = ("SELECT session_id, type, COUNT(*), SUM(CASE WHEN type = 'compaction' "
              "THEN json_extract(data, '$.tier') = 'round_reset' END) FROM events {rows} "
              f"AND type IN ({', '.join(repr(k) for k in _COUNTED_KINDS)}) GROUP BY 1, 2")
_TURNS_SQL = (f"SELECT session_id, {', '.join(f'SUM({expr})' for expr in _TURN_SUMS.values())} FROM events {{rows}} "
              "AND type = 'turn_metrics' GROUP BY 1")
# NOT INDEXED leaves only the rowid (`seq`) to search by: the (session_id, seq) index would serve the GROUP BY, but by
# walking every old event.
_NEW_ROWS = "NOT INDEXED WHERE seq > ?"
_SESSION_ROWS = "WHERE session_id = ?"


def _sql_order(value) -> tuple:
    """SQLite's sort order for a json_extract value: NULL, then numbers, then text."""
    if value is None:
        return (0, 0)
    return (2, value) if isinstance(value, str) else (1, value)


@contextmanager
def _snapshot(conn):
    """Every query in the block sees the same commit: the newest one when the block's first query runs."""
    conn.execute("BEGIN")
    try:
        yield
    finally:
        conn.execute("ROLLBACK")  # it only read


class _EventTallies:
    """One database's event totals, per session (#1176). Events are only inserted, or deleted with their session, and
    `events.seq` is never reused, so `seq > last` finds exactly the ones not yet counted. Kept per session so that a
    deleted session's events leave the totals. In memory only: the first scrape after a start reads the whole table."""

    def __init__(self):
        self._lock = threading.Lock()
        self._last = 0
        self._by_session: dict[str, Counter] = {}  # session id -> {(group, *key): amount}

    @staticmethod
    def _count(conn, rows: str, param) -> dict[str, Counter]:
        found: dict[str, Counter] = {}
        for sid, name, ok, n in conn.execute(_TOOLS_SQL.format(rows=rows), (param,)):
            found.setdefault(sid, Counter())["tool", name, ok] += n
        for sid, kind, n, round_resets in conn.execute(_KINDS_SQL.format(rows=rows), (param,)):
            tally = found.setdefault(sid, Counter())
            tally["kind", kind] += n
            tally["compaction", "round_reset"] += round_resets or 0
        for sid, *sums in conn.execute(_TURNS_SQL.format(rows=rows), (param,)):
            tally = found.setdefault(sid, Counter())
            for name, amount in zip(_TURN_SUMS, sums, strict=True):
                tally["turn", name] += amount or 0
        return found

    def totals(self, conn) -> Counter:
        """Add the events since the last call and sum the sessions that still exist. Must be the first to read in a
        `_snapshot` of `conn`: the snapshot then starts under this lock, so no call sees an older state than the one
        before it (which would drop the sessions made in between)."""
        with self._lock:
            newest = conn.execute("SELECT MAX(seq) FROM events").fetchone()[0] or 0
            added = self._count(conn, _NEW_ROWS, self._last) if newest > self._last else {}
            live = {r[0] for r in conn.execute("SELECT id FROM sessions")}
            # A deleted session took its events along, except any that a late writer added after the delete: count
            # what the table still holds for it, by index and nearly always nothing.
            gone = {}
            for sid in (self._by_session.keys() | added.keys()) - live:
                gone.update(self._count(conn, _SESSION_ROWS, sid))
            # all reads are done: a query that failed above has changed nothing
            for sid, tally in added.items():
                self._by_session.setdefault(sid, Counter()).update(tally)
            for sid in self._by_session.keys() - live - gone.keys():
                del self._by_session[sid]
            self._by_session.update(gone)
            self._last = max(self._last, newest)
            total: Counter = Counter()
            for tally in self._by_session.values():
                total.update(tally)
            return total


def _event_rows(db) -> dict:
    """The event totals behind `_core_metrics`."""
    with _event_tallies_lock:
        tallies = _event_tallies.setdefault(db, _EventTallies())
    total = tallies.totals(db.conn)
    tools = [(*key[1:], n) for key, n in total.items() if key[0] == "tool"]
    return {
        "tools": sorted(tools, key=lambda row: (_sql_order(row[0]), _sql_order(row[1]))),
        "kinds": {key[1]: n for key, n in total.items() if key[0] == "kind"},
        "round_resets": total["compaction", "round_reset"],
        "dead_end": total["turn", "dead_end_retries"],
        "correlated": {tier: total["turn", f"correlated.{tier}"] for tier in _RETRY_TIERS},
        "cache_row": (total["turn", "cache_tokens"], total["turn", "recomputed_tokens"]),
        "activity": (total["turn", "edit_mismatches"], total["turn", "elide_only_compactions"]),
    }


def _core_rows(db) -> dict:
    """The totals behind `_core_metrics`: the event tallies, and aggregates over all of sessions and approvals, whose
    rows change in place and so cannot be counted by adding."""
    with db.lock, _snapshot(db.conn):
        events = _event_rows(db)  # keep first: the snapshot must start under the tallies' lock
        tokens = db.conn.execute(
            "SELECT model, COALESCE(SUM(json_extract(totals, '$.prompt_tokens')), 0), "
            "COALESCE(SUM(json_extract(totals, '$.completion_tokens')), 0), "
            "COALESCE(SUM(json_extract(totals, '$.turns')), 0) FROM sessions GROUP BY model").fetchall()
        approvals = db.conn.execute(
            "SELECT status, COUNT(*), COALESCE(SUM(decided_at - created_at), 0) FROM approvals GROUP BY status"
        ).fetchall()
        finished = db.conn.execute(
            "SELECT status, stop_reason, COUNT(*) FROM sessions WHERE status IN ('done', 'failed', 'cancelled') "
            "GROUP BY 1, 2").fetchall()
    return {**events, "tokens": tokens, "approvals": approvals, "finished": finished}


def _cached_core_rows(db) -> dict:
    """`_core_rows`, reused for CORE_CACHE_SECONDS. One scrape computes while concurrent ones wait for its result."""
    with _core_cache_lock:
        hit = _core_cache.get(db)
        if hit is None or time.monotonic() - hit[0] >= CORE_CACHE_SECONDS:
            hit = (time.monotonic(), _core_rows(db))
            _core_cache[db] = hit
    return hit[1]


def _session_counts(db) -> dict[str, int]:
    """Sessions by status, read on every scrape rather than cached: the real-environment lane reads them right before
    it starts work and must see a session that started a moment ago (#731). The `sessions_status` index keeps it
    cheap."""
    with db.lock:
        return dict(db.conn.execute("SELECT status, COUNT(*) FROM sessions GROUP BY status").fetchall())


def _core_metrics(m: Manager, out: _Out, db) -> dict:
    rows = _cached_core_rows(db)
    by_status = _session_counts(db)
    tokens, tools, kinds = rows["tokens"], rows["tools"], rows["kinds"]
    round_resets, dead_end, correlated = rows["round_resets"], rows["dead_end"], rows["correlated"]
    cache_row, approvals, finished = rows["cache_row"], rows["approvals"], rows["finished"]
    edit_mismatches, elide_only = rows["activity"]
    out.metric("harness_up", "gauge", "The harness daemon is answering.", [({}, 1)])
    out.metric("harness_sessions", "gauge", "Sessions by current status.",
               [({"status": s}, by_status.get(s, 0)) for s in STATUSES])
    out.metric("harness_sessions_finished_total", "counter", "Finished sessions by status and stop reason.",
               [({"status": st, "reason": (r or "").split(":", 1)[0]}, n) for st, r, n in finished])
    positions = m.scheduler.positions()
    out.metric("harness_queue_depth", "gauge", "Sessions waiting for the GPU slot.",
               [({}, sum(1 for p in positions.values() if p > 0))])
    out.metric("harness_gpu_slot_busy", "gauge", "1 while a session holds the GPU slot.",
               [({}, 1 if m.scheduler.holder else 0)])
    out.metric("harness_generating", "gauge", "Model calls in flight.", [({}, len(m.runner.generating))])
    out.metric("harness_tokens_total", "counter", "Tokens across all sessions, compaction summaries included.",
               [({"model": model, "kind": "prompt"}, p) for model, p, _, _ in tokens]
               + [({"model": model, "kind": "completion"}, c) for model, _, c, _ in tokens])
    out.metric("harness_model_turns_total", "counter", "Model turns.", [({"model": model}, t) for model, _, _, t in tokens])
    last = m.runner.last_completion
    if last:
        out.metric("harness_last_turn_tokens_per_second", "gauge", "Speed of the latest model turn.",
                   [({"model": last["model"], "phase": "prompt"}, last["prompt_tps"]),
                    ({"model": last["model"], "phase": "generation"}, last["gen_tps"])])
        out.metric("harness_last_turn_timestamp_seconds", "gauge", "When the latest model turn ended.",
                   [({}, last["at"])])
    out.metric("harness_tool_calls_total", "counter", "Tool calls by tool and outcome.",
               [({"tool": name or "?", "ok": "true" if ok else "false"}, n) for name, ok, n in tools])
    out.metric("harness_events_total", "counter", "Errors, model-call retries, compactions, GPU pauses, and wakes.",
               [({"type": t}, kinds.get(t, 0)) for t in _COUNTED_KINDS])
    out.metric("harness_round_resets_total", "counter",
               "Context round resets from compaction events with tier round_reset.",
               [({}, round_resets)])
    out.metric("harness_dead_end_retries_total", "counter",
               "Native-loop tool calls that repeated a prior failure with the same arguments.",
               [({}, dead_end)])
    out.metric("harness_compaction_correlated_retries_total", "counter",
               "Dead-end retries within 5 model turns after elide, summary, or round_reset. Unit: retries.",
               [({"tier": tier}, correlated[tier]) for tier in _RETRY_TIERS])
    out.metric("harness_edit_mismatch_total", "counter",
               "edit_file calls rejected because old_text did not match exactly once. Unit: calls.",
               [({}, edit_mismatches)])
    out.metric("harness_compaction_elide_only_total", "counter",
               "Compaction passes that elide brought under summarize_at, so no summary call. Unit: passes.",
               [({}, elide_only)])
    out.metric("harness_prompt_cache_tokens_total", "counter",
               "llama-server prompt tokens served from cache versus recomputed (native loop only). Unit: tokens.",
               [({"kind": "cached"}, cache_row[0]), ({"kind": "recomputed"}, cache_row[1])])
    out.metric("harness_approvals_total", "counter", "Approval requests by outcome.",
               [({"status": st}, n) for st, n, _ in approvals])
    out.metric("harness_approval_wait_seconds_total", "counter", "Time approvals waited for a decision.",
               [({"status": st}, secs) for st, _, secs in approvals if st != "pending"])
    out.metric("harness_approvals_pending", "gauge", "Approvals waiting now.",
               [({}, sum(n for st, n, _ in approvals if st == "pending"))])
    return by_status

def _smart_review_metrics(out: _Out, db) -> None:
    with db.lock:
        smart_rows = db.conn.execute(
            "SELECT outcome, COALESCE(NULLIF(escalate_reason, ''), ''), COUNT(*), "
            "COALESCE(SUM(latency_ms), 0), COALESCE(SUM(cost_usd), 0) FROM smart_reviews GROUP BY 1, 2"
        ).fetchall()
    attempts = sum(n for _, _, n, _, _ in smart_rows)
    out.metric("harness_smart_review_attempts_total", "counter",
               "Smart-review provider calls (eligible ASK only).", [({}, attempts)])
    out.metric("harness_smart_review_auto_approvals_total", "counter", "Calls auto-approved in auto mode.",
               [({}, sum(n for outcome, _, n, _, _ in smart_rows if outcome == "auto_approved"))])
    out.metric("harness_smart_review_escalations_total", "counter", "Smart-review escalations by reason.",
               [({"reason": reason or outcome}, n) for outcome, reason, n, _, _ in smart_rows
                if outcome in ("escalated", "failed")])
    out.metric("harness_smart_review_failures_total", "counter", "Smart-review provider or schema failures.",
               [({"reason": reason or "provider error"}, n) for outcome, reason, n, _, _ in smart_rows
                if outcome == "failed"])
    out.metric("harness_smart_review_latency_ms_total", "counter", "Smart-review provider latency.",
               [({}, sum(ms for _, _, _, ms, _ in smart_rows))])
    out.metric("harness_smart_review_cost_usd_total", "counter",
               "Estimated or API-reported smart-review cost.",
               [({}, sum(cost for _, _, _, _, cost in smart_rows))])


def _backend_metrics(m: Manager, out: _Out, db) -> None:
    backend_limits, backend_costs = [], []
    for name in m.cfg.backends:
        state = db.usage.get_backend_usage(name)["data"]
        windows = state.get("unifiedWindows") or {}
        if state.get("rateLimitType") and state.get("utilization") is not None:
            windows = {**windows, state["rateLimitType"]: {"utilization": state["utilization"]}}
        for window, value in windows.items():
            if isinstance(value, dict) and value.get("utilization") is not None:
                backend_limits.append(({"backend": name, "window": window}, value["utilization"]))
        # One series per tool profile (#638); a backend with no usage yet still shows a zero default series.
        by_profile = db.usage.usage_by_profile(name, 0) or {"default": {"cost_usd": 0}}
        backend_costs += [({"backend": name, "tool_profile": profile}, tally["cost_usd"])
                          for profile, tally in sorted(by_profile.items())]
    out.metric("harness_backend_utilization", "gauge", "Latest hosted-backend utilization from 0 to 1.",
               backend_limits)
    out.metric("harness_backend_cost_usd_total", "counter", "Hosted-backend reported cost estimate.",
               backend_costs)


def _runner_metrics(m: Manager, out: _Out) -> None:
    hub = m.hub.status()
    out.metric("harness_runner_online", "gauge", "1 while a runner (the MacBook) is connected.",
               [({"runner": r["name"]}, 1 if r["online"] else 0) for r in hub])


def _canary_metrics(m: Manager, out: _Out) -> None:
    """Latest results only (cfg.canary.metrics_limit), labelled by short SHA, to bound label cardinality (#265)."""
    from .canary import CanaryStore, SHORT_SHA
    rows = CanaryStore(m.db).latest(m.cfg.canary.metrics_limit)
    for name, key, help_ in (("harness_canary_pass_rate", "pass_rate", "Canary pass rate (0-1) per commit."),
                             ("harness_canary_turns", "turns", "Agent turns used by the canary run."),
                             ("harness_canary_prompt_tokens", "prompt_tokens", "Prompt tokens used by the canary run."),
                             ("harness_canary_wall_seconds", "wall_seconds", "Seconds the canary run's attempts had the GPU.")):
        out.metric(name, "gauge", help_, [({"sha": r["sha"][:SHORT_SHA]}, r[key]) for r in rows])
    _silence_metrics(m, out)


def _silence_metrics(m: Manager, out: _Out) -> None:
    """Whether the canary has gone quiet and whether a manual GPU hold is why (#732). Exported whether or not the
    canary is enabled: with no result ever the age is +Inf."""
    from .canary import CanaryStore
    store, now = CanaryStore(m.db), time.time()
    last = store.last_complete_at()
    out.metric("harness_canary_last_complete_age_seconds", "gauge",
               "Seconds since the newest complete canary result (+Inf when there is none).",
               [({}, now - last if last is not None else math.inf)])
    finished = store.last_finished_complete_at()
    if finished is not None:  # absent, not 0, when there is none: the production sweep reads it (#1071)
        out.metric("harness_canary_last_complete_timestamp_seconds", "gauge",
                   "Unix time the newest complete canary row finished.", [({}, finished)])
    out.metric("harness_canary_consecutive_unrun_slots", "gauge",
               "Nightly canary slots in a row that ended blocked or skipped.", [({}, len(store.unrun_streak()))])
    guard = getattr(m, "guard", None)
    out.metric("harness_gpu_manual_hold_age_seconds", "gauge", "Seconds the manual GPU hold has lasted (0 when none).",
               [({}, guard.hold_age(now) if guard is not None else 0)])


def _maintenance_metrics(m: Manager, out: _Out) -> None:
    if m.maintenance.last_report.get("at"):
        out.metric("harness_cleanup_last_run_timestamp_seconds", "gauge", "Last cleanup run.",
                   [({}, m.maintenance.last_report["at"])])
    try:
        free = shutil.disk_usage(m.cfg.data_dir).free
        out.metric("harness_data_disk_free_bytes", "gauge", "Free space on the data drive.", [({}, free)])
    except OSError:
        pass


def _app_session_metrics(out: _Out, db) -> None:
    """Every App's sessions by status, in total and from the index (no App store is read, no App is named): the
    real-environment lane must see a live hosted App session to yield to it (#731). A lone Database has no App stores:
    `harness_sessions` already counts all its sessions."""
    counts = db.app_session_counts() if hasattr(type(db), "app_session_counts") else {}
    out.metric("harness_app_sessions", "gauge", "Sessions of every App, by current status (Web's are harness_sessions).",
               [({"status": s}, counts.get(s, 0)) for s in STATUSES])


def _skill_metrics(out: _Out, db, by_status) -> None:
    active = sum(by_status.get(s, 0) for s in ACTIVE)
    out.metric("harness_sessions_active", "gauge", "Sessions not yet finished.", [({}, active)])



def render(m: Manager) -> str:
    """Blocking (SQLite on a pooled read connection): the endpoint runs it in a worker thread. Sessions and their
    rows are counted in Web's store, which holds the owner's and members' (#330 decision 4); everything else in the
    main store. App sessions are counted in each App's metadata, and in total by status (`harness_app_sessions`)."""
    db, out = m.db, _Out()
    web = db.for_app("")
    with db.reading(), web.reading():
        by_status = _core_metrics(m, out, web)
        _smart_review_metrics(out, web)
        _backend_metrics(m, out, db)
        m.modules.metrics(out, db)  # add-on modules' own (images, image archive)
        _runner_metrics(m, out)
        _canary_metrics(m, out)
        _maintenance_metrics(m, out)
        _skill_metrics(out, db, by_status)
        _app_session_metrics(out, db)
    _telemetry_metrics(out)
    return "\n".join(out.lines) + "\n"
