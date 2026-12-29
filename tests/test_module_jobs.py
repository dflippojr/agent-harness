"""Jobs extraction: isolated databases and fake sessions, never production jobs."""
import asyncio
import itertools
import re
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from harness.api import create_app
from harness.db import Database
from harness.llm import Completion
from harness.manager import Manager
from harness_modules.jobs import settings, service
from harness_modules.jobs.store import JobStore
from test_daemon import make_cfg, Script


def jobs_manager(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.runners = {}
    for section in (cfg.memory_library, cfg.remote_control, cfg.notify, cfg.gpu_guard):
        section.enabled = False
    cfg.jobs.enabled = True
    return Manager(cfg, chat=Script([Completion(content="fake answer")]))


def test_live_poll_and_enable_check(tmp_path):
    m = jobs_manager(tmp_path)
    specs = {s.key: s for s in settings.specs()}
    assert specs["jobs.enabled"].enable_check(m.cfg) == []
    m.cfg.jobs.poll_seconds = 50
    specs["jobs.poll_seconds"].live_apply(m, 30, 50)
    assert m.jobs.poll_seconds == 50
    settings.apply_jobs_poll(SimpleNamespace(jobs=None), 30, 50)
    m.db.close()


def test_job_and_template_error_paths(tmp_path):
    m = jobs_manager(tmp_path)
    with TestClient(create_app(m)) as client:
        for verb in (client.get, client.delete, client.post):
            path = "/jobs/missing/run" if verb == client.post else "/jobs/missing"
            assert verb(path).status_code == 404
        body = {"name": "Fake", "prompt": "fake", "cron": "@daily"}
        assert client.put("/jobs/missing", json=body).status_code == 404
        jid = client.post("/jobs", json=body).json()["id"]
        assert client.put(f"/jobs/{jid}", json={**body, "cron": "bad"}).status_code == 400
        JobStore(m.db).update_job(jid, last_session_id="fake-session")
        m._is_active = lambda sid: True
        assert client.post(f"/jobs/{jid}/run").status_code == 409
        assert len(client.get("/jobs/preview", params={"cron": "@daily", "count": 99}).json()["next"]) == 10
        assert len(client.get("/jobs/preview", params={"cron": "@daily", "count": 0}).json()["next"]) == 1
        assert client.put("/templates/missing", json={"name": "x", "prompt": "y"}).status_code == 404
        assert client.delete("/templates/missing").status_code == 404
        for extra in ({"name": " "}, {"prompt": " "}, {"project": "missing"},
                      {"backend": "missing"}, {"model": "missing"}):
            assert client.post("/templates", json={"name": "x", "prompt": "y", **extra}).status_code == 400


@pytest.mark.parametrize("extra", [{"name": ""}, {"prompt": ""}, {"backend": "missing"},
                                   {"model": "missing"}, {"notify": "bad"}])
def test_validate_rejects_invalid_job(extra):
    with pytest.raises(ValueError):
        service.validate({"name": "fake", "prompt": "fake", "cron": "@daily", **extra}, {"scratch": object()}, {})


def test_scheduler_failures_do_not_block_other_jobs(tmp_path):
    m = jobs_manager(tmp_path)
    job = service.validate({"name": "Fake", "prompt": "fake", "cron": "@daily"}, m.cfg.projects, m.cfg.models)
    now = time.time()
    JobStore(m.db).insert_job({**job, "id": "fake-job", "next_run_at": now - 60})  # due, inside catch_up (#1102)
    def fail(*args, **kwargs):
        raise ValueError("fake failure")
    m.jobs.create = fail
    assert m.jobs.tick(now) == []
    assert JobStore(m.db).get_job("fake-job")["last_error"] == "fake failure"
    assert JobStore(m.db).get_job("fake-job")["next_run_at"] > now
    async def lifecycle():
        m.jobs.start()
        task = m.jobs._task
        m.jobs.start()
        assert m.jobs._task is task
        await m.jobs.stop()
        await m.jobs.stop()
        assert m.jobs._task is None
    asyncio.run(lifecycle())
    m.db.close()


# #933: an empty list item must not widen a cron field to every value.
EMPTY_ITEM_CRONS = ["0,30, * * * *", "0 9 1,,15 * *", "0 9 * * mon,"]


@pytest.mark.parametrize("cron", EMPTY_ITEM_CRONS)
def test_cron_rejects_empty_list_item(cron):
    with pytest.raises(service.CronError):
        service.Cron(cron)


@pytest.mark.parametrize("cron", EMPTY_ITEM_CRONS)
def test_job_routes_reject_empty_list_item(tmp_path, cron):
    m = jobs_manager(tmp_path)
    with TestClient(create_app(m)) as client:
        body = {"name": "Fake", "prompt": "fake", "cron": cron}
        assert client.post("/jobs", json=body).status_code == 400
        jid = client.post("/jobs", json={**body, "cron": "@daily"}).json()["id"]
        assert client.put(f"/jobs/{jid}", json=body).status_code == 400
        assert client.get(f"/jobs/{jid}").json()["cron"] == "0 0 * * *"  # @daily, unchanged
        preview = client.get("/jobs/preview", params={"cron": cron})
        assert preview.status_code == 200 and preview.json()["ok"] is False
    m.db.close()


def test_cron_empty_step_base_stays_wildcard():
    assert service.Cron("/15 * * * *").minutes == {0, 15, 30, 45}


# Class-level check (#933), bug class "a malformed list item is accepted": the parser may accept only strings in
# the cron list grammar. Every string of 1-5 characters over the field's alphabet is tried in the minute field; any
# string Cron accepts must match the reference grammar. Name lookup (`mon`) is out of scope here: numeric fields only.
CRON_ITEM = r"(?:(?:\*|\d+(?:-\d+)?)(?:/\d+)?|/\d+)"
CRON_LIST = re.compile(rf"{CRON_ITEM}(?:,{CRON_ITEM})*")


def test_cron_accepts_only_the_list_grammar():
    accepted_off_grammar = []
    for size in range(1, 6):
        for chars in itertools.product("05*,-/", repeat=size):
            field = "".join(chars)
            try:
                service.Cron(f"{field} * * * *")
            except service.CronError:
                continue
            if not CRON_LIST.fullmatch(field):
                accepted_off_grammar.append(field)
    assert accepted_off_grammar == []


def _stale_and_good_jobs(m, next_run_at: float) -> list[str]:
    """A job saved before #933 with `0,30,` beside a good one; returns the list create() appends job ids to."""
    good = service.validate({"name": "Good", "prompt": "fake", "cron": "@daily"}, m.cfg.projects, m.cfg.models)
    JobStore(m.db).insert_job({**good, "cron": "0,30, * * * *", "id": "fake-stale", "next_run_at": next_run_at})
    JobStore(m.db).insert_job({**good, "id": "fake-good", "next_run_at": next_run_at})
    started: list[str] = []
    m.jobs.create = lambda *args, **kwargs: started.append(kwargs["job_id"]) or {"id": f"s-{len(started)}"}
    return started


NOON = datetime(2026, 6, 15, 12, 0).timestamp()


def _assert_parked(m):
    stale = JobStore(m.db).get_job("fake-stale")
    assert stale["next_run_at"] is None
    assert "empty list item" in stale["last_error"]


def test_tick_parks_stored_job_with_empty_list_item(tmp_path):
    """The job falls due while the daemon runs: tick() parks it instead of starting a session, and runs the other."""
    m = jobs_manager(tmp_path)
    now = NOON  # fixed midday: the good @daily job cannot fall due during the test
    started = _stale_and_good_jobs(m, now - 10)
    assert len(m.jobs.tick(now)) == 1
    assert started == ["fake-good"]
    _assert_parked(m)
    assert m.jobs.tick(now + 60) == [] and started == ["fake-good"]
    m.db.close()


def test_catch_up_parks_stored_job_with_empty_list_item(tmp_path):
    """Missed beyond the catch-up window while the daemon was down: startup parks it instead of failing."""
    m = jobs_manager(tmp_path)
    now = NOON
    started = _stale_and_good_jobs(m, now - 7 * 24 * 3600)
    m.jobs._catch_up(now)
    _assert_parked(m)
    assert JobStore(m.db).get_job("fake-good")["next_run_at"] > now  # the good job's miss is skipped and rescheduled as usual
    assert m.jobs.tick(now) == [] and started == []
    m.db.close()


# #934 / #971: a schedule that parses but never matches, and an out-of-range catch_up_minutes.
NEVER_MATCHES = ["0 0 30 2 *", "0 0 31 4 *"]
CATCH_UP_MAX = 525600  # one year in minutes (owner decision on #934)


@pytest.mark.parametrize("cron", NEVER_MATCHES)
def test_job_routes_reject_never_matching_schedule(tmp_path, cron):
    m = jobs_manager(tmp_path)
    with TestClient(create_app(m)) as client:
        body = {"name": "Fake", "prompt": "fake", "cron": cron}
        created = client.post("/jobs", json=body)
        assert created.status_code == 400 and "never matches" in created.json()["detail"]
        assert client.get("/jobs").json() == []
        jid = client.post("/jobs", json={**body, "cron": "@daily"}).json()["id"]
        updated = client.put(f"/jobs/{jid}", json=body)
        assert updated.status_code == 400 and "never matches" in updated.json()["detail"]
        assert client.get(f"/jobs/{jid}").json()["cron"] == "0 0 * * *"
    m.db.close()


@pytest.mark.parametrize("cron", NEVER_MATCHES)
def test_preview_answers_ok_false_for_a_schedule_create_rejects(tmp_path, cron):
    """#971 (owner decision): preview reports on the input, so a cron create and update reject with 400 gets 200."""
    m = jobs_manager(tmp_path)
    with TestClient(create_app(m)) as client:
        preview = client.get("/jobs/preview", params={"cron": cron})
        assert preview.status_code == 200
        assert preview.json()["ok"] is False and "never matches" in preview.json()["error"]
    m.db.close()


@pytest.mark.parametrize("minutes", [CATCH_UP_MAX + 1, 10**20])
def test_job_routes_reject_catch_up_minutes_above_a_year(tmp_path, minutes):
    m = jobs_manager(tmp_path)
    with TestClient(create_app(m)) as client:
        body = {"name": "Fake", "prompt": "fake", "cron": "@daily"}
        assert client.post("/jobs", json={**body, "catch_up_minutes": minutes}).status_code == 422
        assert client.get("/jobs").json() == []
        jid = client.post("/jobs", json=body).json()["id"]
        before = len(m.db.accounts.list_audit())
        assert client.put(f"/jobs/{jid}", json={**body, "catch_up_minutes": minutes}).status_code == 422
        assert client.get(f"/jobs/{jid}").json()["catch_up_minutes"] == 360
        assert len(m.db.accounts.list_audit()) == before
    with pytest.raises(ValueError):
        service.validate({**body, "catch_up_minutes": minutes}, m.cfg.projects, m.cfg.models)
    m.db.close()


def test_job_routes_accept_catch_up_minutes_of_a_year(tmp_path):
    m = jobs_manager(tmp_path)
    with TestClient(create_app(m)) as client:
        body = {"name": "Fake", "prompt": "fake", "cron": "@daily", "catch_up_minutes": CATCH_UP_MAX}
        created = client.post("/jobs", json=body)
        assert created.status_code == 201 and created.json()["catch_up_minutes"] == CATCH_UP_MAX
        updated = client.put(f"/jobs/{created.json()['id']}", json=body)
        assert updated.status_code == 200 and updated.json()["catch_up_minutes"] == CATCH_UP_MAX
    m.db.close()


def test_job_stored_with_catch_up_above_the_bound_still_reads(tmp_path):
    """A job saved before the bound existed must not turn GET and list into 500s through response validation."""
    m = jobs_manager(tmp_path)
    job = service.validate({"name": "Fake", "prompt": "fake", "cron": "@daily"}, m.cfg.projects, m.cfg.models)
    JobStore(m.db).insert_job({**job, "id": "old-job", "next_run_at": None, "catch_up_minutes": 10**12})
    with TestClient(create_app(m)) as client:
        assert client.get("/jobs/old-job").json()["catch_up_minutes"] == 10**12
        assert client.get("/jobs").status_code == 200
    m.db.close()


# Class-level check (#934), bug class "input accepted by validation, then fails downstream with a 5xx": every
# day-of-month x month schedule (the dates that can never exist among them) and the catch_up_minutes boundaries,
# through create, update and preview. No answer may be a server error; whatever create accepts must be stored.
def test_job_routes_never_answer_5xx_for_schedule_or_catch_up_input(tmp_path):
    m = jobs_manager(tmp_path)
    failures = []
    with TestClient(create_app(m), raise_server_exceptions=False) as client:
        base = {"name": "Fake", "prompt": "fake", "cron": "@daily"}
        jid = client.post("/jobs", json=base).json()["id"]
        cases = [{"cron": f"0 0 {day} {month} *"} for month in range(1, 13) for day in range(1, 32)]
        cases += [{"catch_up_minutes": n} for n in (-1, 0, CATCH_UP_MAX, CATCH_UP_MAX + 1, 2**63 - 1, 2**63, 10**20)]
        for extra in cases:
            body = {**base, **extra}
            answers = {"POST /jobs": client.post("/jobs", json=body), "PUT /jobs/{id}": client.put(f"/jobs/{jid}", json=body)}
            if "cron" in extra:
                answers["GET /jobs/preview"] = client.get("/jobs/preview", params={"cron": extra["cron"]})
            for route, answer in answers.items():
                if answer.status_code >= 500:
                    failures.append((route, extra, answer.status_code))
            created = answers["POST /jobs"]
            if created.status_code == 201:
                assert client.get(f"/jobs/{created.json()['id']}").status_code == 200
    assert failures == []
    m.db.close()


def test_job_integer_fields_fit_sqlite():
    """Every integer field a client sends is rejected by the request model before it can overflow SQLite's signed
    64-bit INTEGER (the 422 comes from the model, before any route code runs)."""
    from pydantic import ValidationError
    from harness_modules.jobs.routes import Job
    base = {"name": "Fake", "prompt": "fake", "cron": "@daily"}
    for name, field in Job.model_fields.items():
        if field.annotation is int:
            with pytest.raises(ValidationError):
                Job.model_validate({**base, name: 2**63})


# #1102 (owner decision): the catch_up_minutes limit applies on every tick, not only at daemon start.
def _scheduler_with_daily_job(tmp_path, catch_up_minutes):
    db = Database(tmp_path / "h.sqlite3")
    started = []
    scheduler = service.JobScheduler(db, lambda prompt, **kw: started.append(kw["job_id"]) or {"id": "s1"},
                                     lambda _s: False)
    store = JobStore(db)
    t0 = 1_800_000_000.0
    store.insert_job({"id": "j", "name": "j", "prompt": "p", "project": "scratch", "backend": "local", "model": "",
                      "notify": "low", "enabled": True, "catch_up_minutes": catch_up_minutes, "cron": "0 3 * * *",
                      "next_run_at": service.Cron("0 3 * * *").next_after(t0)})
    return db, scheduler, store, started


def test_tick_skips_a_slot_missed_for_longer_than_catch_up(tmp_path):
    db, scheduler, store, started = _scheduler_with_daily_job(tmp_path, 60)
    slot = store.get_job("j")["next_run_at"]
    scheduler._catch_up(slot - 3600)  # the daemon starts an hour before the slot: nothing is due
    now = slot + 2 * 86400
    assert scheduler.tick(now) == []  # two days without a tick, no restart
    job = store.get_job("j")
    db.close()
    assert started == []
    assert "missed" in job["last_skip"]
    assert job["next_run_at"] == service.Cron("0 3 * * *").next_slot(now, job.get("created_at")) > now


def test_tick_runs_a_slot_missed_within_catch_up(tmp_path):
    db, scheduler, store, started = _scheduler_with_daily_job(tmp_path, 60)
    slot = store.get_job("j")["next_run_at"]
    assert len(scheduler.tick(slot + 59 * 60)) == 1  # a 59-minute stall is inside the limit
    db.close()
    assert started == ["j"]


@pytest.mark.parametrize("late", [0, 1, 30, 59])
def test_tick_runs_a_job_without_catch_up_on_an_ordinary_late_tick(tmp_path, late):
    """catch_up_minutes 0 never catches up a real miss, but a tick that lands within one poll of the slot is on time."""
    db, scheduler, store, started = _scheduler_with_daily_job(tmp_path, 0)
    slot = store.get_job("j")["next_run_at"]
    scheduler.tick(slot + late)
    db.close()
    assert started == ["j"]


def test_tick_skips_a_job_without_catch_up_after_a_stall(tmp_path):
    db, scheduler, store, started = _scheduler_with_daily_job(tmp_path, 0)
    slot = store.get_job("j")["next_run_at"]
    scheduler.tick(slot + 600)
    job = store.get_job("j")
    db.close()
    assert started == [] and "missed" in job["last_skip"]


# A job that is due when it is saved: the slot has passed and the scheduler has not looked yet. No scheduler looks by
# itself here (`poll_seconds` is an hour); each test does it with `tick`.
def _due_job(client, m, **fields) -> dict:
    body = {"name": "Report", "prompt": "check", "cron": "0 8 * * *", **fields}
    made = client.post("/jobs", json=body)
    assert made.status_code == 201, made.text
    JobStore(m.db).update_job(made.json()["id"], next_run_at=time.time() - 5)
    return {"id": made.json()["id"], "body": body}


def _tick(client, m) -> int:
    return len(client.portal.call(m.jobs.tick, time.time()))


@pytest.fixture
def quiet_jobs(tmp_path):
    m = jobs_manager(tmp_path)
    m.cfg.jobs.poll_seconds = 3600
    m.jobs.poll_seconds = 3600
    with TestClient(create_app(m)) as client:
        yield client, m


@pytest.mark.parametrize("cron, again", [("0 8 * * *", "0 8 * * *"), ("@daily", "0  0 * * *"), ("0 8 * * 1", "0 8 * * mon")])
def test_a_due_job_that_is_saved_still_runs_once(quiet_jobs, cron, again):
    client, m = quiet_jobs
    job = _due_job(client, m, cron=cron)
    saved = client.put(f"/jobs/{job['id']}", json={**job["body"], "prompt": "check more", "cron": again}).json()
    assert saved["next_run_at"] <= time.time() and saved["last_skip"] == ""
    assert _tick(client, m) == 1
    # Saved again while that run goes on or after it: it doesn't start a second time.
    saved = client.put(f"/jobs/{job['id']}", json={**job["body"], "cron": again}).json()
    assert saved["next_run_at"] > time.time()
    assert _tick(client, m) == 0
    [run] = client.get(f"/jobs/{job['id']}").json()["recent"]
    assert "check more" in m.original_prompt(run["id"])


def test_a_due_run_that_a_changed_schedule_drops_is_noted(quiet_jobs):
    client, m = quiet_jobs
    job = _due_job(client, m)
    saved = client.put(f"/jobs/{job['id']}", json={**job["body"], "cron": "0 9 * * *"}).json()
    assert saved["next_run_at"] > time.time()
    assert "the schedule was changed before the due run started" in saved["last_skip"]
    assert _tick(client, m) == 0
    # Nothing is due now, so another change drops nothing and leaves no note.
    JobStore(m.db).update_job(job["id"], last_skip="")
    assert client.put(f"/jobs/{job['id']}", json=job["body"]).json()["last_skip"] == ""


def test_a_job_switched_off_when_due_does_not_run_when_it_is_switched_on_again(quiet_jobs):
    client, m = quiet_jobs
    job = _due_job(client, m)
    off = client.put(f"/jobs/{job['id']}", json={**job["body"], "enabled": False}).json()
    assert off["last_skip"] == "" and off["next_run_at"] > time.time() and _tick(client, m) == 0
    JobStore(m.db).update_job(job["id"], next_run_at=time.time() - 5)  # its next slot passes while it is off
    on = client.put(f"/jobs/{job['id']}", json=job["body"]).json()
    assert on["next_run_at"] > time.time() and on["last_skip"] == ""
    assert _tick(client, m) == 0


def test_a_save_puts_right_a_plan_from_a_clock_that_stood_ahead(quiet_jobs):
    client, m = quiet_jobs
    body = {"name": "Report", "prompt": "check", "cron": "0 8 * * *"}
    jid = client.post("/jobs", json=body).json()["id"]
    client.portal.call(m.jobs.tick, time.time() + 4 * 365 * 86400)  # one look: the slot is long missed, the next is planned
    assert client.get(f"/jobs/{jid}").json()["next_run_at"] > time.time() + 1000 * 86400
    saved = client.put(f"/jobs/{jid}", json=body).json()
    assert time.time() < saved["next_run_at"] < time.time() + 2 * 86400


def _job(cron: str, next_run_at: float, last_run_at: float | None = None, created_at: float = 1.0) -> dict:
    return {"enabled": 1, "cron": cron, "next_run_at": next_run_at, "last_run_at": last_run_at, "created_at": created_at}


def _saved(old: dict, now: float) -> float:
    plan = service.plan_saved(old, {"enabled": True, "cron": old["cron"]}, now)
    assert set(plan) == {"next_run_at"}
    return plan["next_run_at"]


def test_a_save_after_the_clock_went_back_does_not_plan_a_slot_that_has_run_again():
    daily = service.Cron("0 8 * * *")
    slot = daily.next_after(1_800_000_000.0)
    tomorrow = daily.next_after(slot)
    assert _saved(_job("0 8 * * *", tomorrow, last_run_at=slot + 10), slot - 60) == tomorrow
    # The same plan without that run is from a clock that stood a day ahead: today's slot is still to come.
    assert _saved(_job("0 8 * * *", tomorrow, last_run_at=slot - 86400), slot - 60) == slot
    assert _saved(_job("0 8 * * *", tomorrow), slot - 60) == slot


def test_a_save_puts_right_a_plan_from_another_time_zone(monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setattr(service, "LOCAL", service.ZoneClock(ZoneInfo("Asia/Tokyo")))
    planned = service.Cron("0 8 * * *").next_after(now)
    monkeypatch.setattr(service, "LOCAL", service.ZoneClock(ZoneInfo("America/New_York")))
    assert datetime.fromtimestamp(planned, ZoneInfo("America/New_York")).hour != 8
    saved = _saved(_job("0 8 * * *", planned), now)
    assert datetime.fromtimestamp(saved, ZoneInfo("America/New_York")).hour == 8
    assert _saved(_job("0 8 * * *", planned), planned + 5) == planned  # due by now: it still runs
    # Earlier than the next time and yet none of this schedule: planned in London, 08:00 there is 03:00 here.
    london = datetime.fromtimestamp(saved, ZoneInfo("America/New_York")).replace(hour=3).timestamp()
    assert _saved(_job("0 8 * * *", london), london - 60) == saved


@pytest.mark.parametrize("cron", ["30 1 * * *", "30 2 * * *", "*/30 * * * *", "0 3 * * *"])
@pytest.mark.parametrize("change", [datetime(2027, 3, 14, 7, tzinfo=timezone.utc), datetime(2027, 11, 7, 6, tzinfo=timezone.utc)])
def test_a_save_around_a_clock_change_leaves_the_plan_alone(monkeypatch, cron, change):
    """Whenever the job was made (before the change or in the repeated hour), planned and saved."""
    monkeypatch.setattr(service, "LOCAL", service.ZoneClock(ZoneInfo("America/New_York")))
    times = [change.timestamp() + minutes * 60 for minutes in range(-150, 151, 25)]
    for i, created in enumerate(times):
        for j, planned_at in enumerate(times[i:], i):
            plan = service.Cron(cron).next_slot(planned_at, created)
            for now in times[j:]:
                assert _saved(_job(cron, plan, created_at=created), now) == plan
