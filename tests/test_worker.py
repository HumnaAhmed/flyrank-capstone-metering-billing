"""Background job, retries, failure alerts and worker permissions (real PostgreSQL)."""

import json
import logging
import os
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import psycopg
import pytest
from sqlalchemy import text

from conftest import ADMIN_URL, APP_URL, add_usage, admin_database, local_env, provision_tenant

from app import worker as worker_cli
from app.jobs import db as worker_database
from app.jobs.config import worker_settings
from app.jobs.repository import JobRepository
from app.jobs.service import (
    CLOSE_GRACE,
    JobService,
    PermanentJobError,
    period_bounds,
    previous_month,
    retry_delay,
    rollup_monthly_usage,
)
from app.services import month_window, utc_now

WORKER_URL = os.environ.get("METERFLOW_TEST_WORKER_URL") or local_env.get("METERFLOW_TEST_WORKER_URL")
if not WORKER_URL:
    pytest.skip(
        "Set METERFLOW_TEST_WORKER_URL (meterflow_worker) to run worker tests.",
        allow_module_level=True,
    )
if urlparse(WORKER_URL).path.lstrip("/") != admin_database:
    raise RuntimeError("METERFLOW_TEST_WORKER_URL must name the same _test database.")
BILLING_URL = os.environ.get("METERFLOW_TEST_BILLING_URL") or local_env.get("METERFLOW_TEST_BILLING_URL")

ROOT = Path(__file__).resolve().parent.parent
CANARY = "sk_test_CANARY postgresql://user:hunter2@host/db {'customer': 'private'}"
MONTH = previous_month(utc_now())
MONTH_START, MONTH_END = month_window(datetime(MONTH.year, MONTH.month, 1, tzinfo=timezone.utc))


def plain(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://", 1)


def query(sql: str, params: tuple = (), url: str = ADMIN_URL) -> list[tuple]:
    with psycopg.connect(plain(url)) as conn:
        cursor = conn.execute(sql, params)
        return cursor.fetchall() if cursor.description else []


@pytest.fixture(autouse=True)
def use_worker_database(monkeypatch):
    monkeypatch.setattr(worker_settings, "worker_database_url", WORKER_URL)


def make_tenant(name: str = "Tenant") -> uuid.UUID:
    return provision_tenant(name)[2]


def service(handler=rollup_monthly_usage, **kwargs) -> JobService:
    kwargs.setdefault("retry_base_seconds", 30)
    return JobService(handler=handler, **kwargs)


def job() -> dict:
    with psycopg.connect(ADMIN_URL, row_factory=psycopg.rows.dict_row) as conn:
        rows = conn.execute("SELECT * FROM background_jobs").fetchall()
    assert len(rows) == 1
    return rows[0]


def alerts() -> list[tuple]:
    return query("SELECT job_id, attempts, category FROM job_alerts")


def rollups() -> list[tuple]:
    return query(
        "SELECT tenant_id, api_calls, ai_tokens, input_tokens, cached_input_tokens,"
        " output_tokens, reasoning_tokens, known_cost_microusd, priced_events,"
        " unpriced_events FROM usage_rollups"
    )


def make_due() -> None:
    query("UPDATE background_jobs SET run_after = now() - interval '1 second'")


def expire_lease() -> None:
    query("UPDATE background_jobs SET lease_expires_at = now() - interval '1 second'"
          " WHERE status = 'running'")


def always_fail(repository, claimed):
    raise RuntimeError(CANARY)


class Recorder:
    """A handler that counts calls, fails the first `failures` and then does the work."""

    def __init__(self, failures: int = 0):
        self.failures = failures
        self.calls = []
        self.lock = threading.Lock()

    def __call__(self, repository, claimed):
        with self.lock:
            self.calls.append(claimed["id"])
            fail = len(self.calls) <= self.failures
        if fail:
            raise ConnectionError(CANARY)
        rollup_monthly_usage(repository, claimed)


def cli(*args: str, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "app.worker", *args],
        cwd=ROOT,
        env={**os.environ, "WORKER_DATABASE_URL": WORKER_URL, **env},
        capture_output=True,
        text=True,
        timeout=60,
    )


# Pure rules


def test_backoff_doubles_from_the_base_delay():
    assert [retry_delay(attempt, 5) for attempt in (1, 2, 3)] == [5, 10, 20]


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 1, 1, 0, 30, tzinfo=timezone.utc), date(2025, 11, 1)),
        (datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc), date(2025, 12, 1)),
        (datetime(2026, 3, 31, 23, 0, tzinfo=timezone.utc), date(2026, 2, 1)),
    ],
)
def test_previous_month_waits_for_the_close_grace(now, expected):
    assert previous_month(now) == expected


def test_a_month_is_not_closed_until_the_grace_has_passed():
    end = datetime(2026, 4, 1, tzinfo=timezone.utc)
    with pytest.raises(PermanentJobError):
        period_bounds(date(2026, 3, 1), end + CLOSE_GRACE - timedelta(seconds=1))
    assert period_bounds(date(2026, 3, 1), end + CLOSE_GRACE)[1] == end


# Successful processing


def test_job_rolls_up_exactly_the_closed_month():
    tenant, other = make_tenant("A"), make_tenant("B")
    add_usage(tenant, "api_call", 1, occurred_at=MONTH_START)
    add_usage(tenant, "ai_token", 30, tokens=(12, 2, 18, 4), cost_microusd=200,
              pricing_version="v", occurred_at=MONTH_START)
    add_usage(tenant, "ai_token", 7, occurred_at=MONTH_END - timedelta(microseconds=1))
    add_usage(tenant, "api_call", 100, occurred_at=MONTH_START - timedelta(microseconds=1))
    add_usage(tenant, "api_call", 100, occurred_at=MONTH_END)
    add_usage(other, "api_call", 9, occurred_at=MONTH_START)

    jobs = service()
    assert jobs.enqueue(MONTH, tenant) == 1
    assert jobs.run_next() is True

    assert rollups() == [(tenant, 1, 37, 19, 2, 18, 4, 201, 1, 1)]  # 1 API call + 200
    row = job()
    assert (row["status"], row["attempts"], row["last_error"]) == ("completed", 1, None)
    assert row["completed_at"] is not None and row["lease_token"] is None
    assert alerts() == []
    assert jobs.run_next() is False


def test_a_month_without_usage_rolls_up_to_zero():
    tenant = make_tenant()
    jobs = service()
    jobs.enqueue(MONTH)
    assert jobs.run_next() is True
    assert rollups() == [(tenant, 0, 0, 0, 0, 0, 0, 0, 0, 0)]


def test_duplicate_enqueue_adds_nothing_and_never_reruns_completed_work():
    make_tenant()
    handler = Recorder()
    jobs = service(handler)
    assert jobs.enqueue(MONTH) == 1
    assert jobs.enqueue(MONTH) == 0
    assert jobs.run_next() is True
    assert jobs.enqueue(MONTH) == 0
    assert jobs.run_next() is False
    assert len(handler.calls) == 1 and len(rollups()) == 1


def test_an_empty_queue_is_reported_as_idle():
    assert service().run_next() is False
    done = cli("run", "--once")
    assert done.returncode == 0 and "worker_idle processed=0" in done.stderr


def test_jobs_survive_between_worker_processes():
    tenant = make_tenant()
    queued = cli("enqueue")
    assert json.loads(queued.stdout) == {"month": f"{MONTH:%Y-%m}", "enqueued": 1}
    assert job()["status"] == "pending"

    processed = cli("run", "--once")
    assert processed.returncode == 0, processed.stderr
    listed = json.loads(cli("status").stdout)
    assert (listed["tenant_id"], listed["status"], listed["attempts"]) == (str(tenant), "completed", 1)


def test_the_continuous_worker_schedules_last_month_itself():
    make_tenant()
    worker = subprocess.Popen(
        [sys.executable, "-m", "app.worker", "run"],
        cwd=ROOT,
        env={**os.environ, "WORKER_DATABASE_URL": WORKER_URL, "WORKER_POLL_SECONDS": "0.1"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while query("SELECT status FROM background_jobs") != [("completed",)]:
            assert worker.poll() is None and time.monotonic() < deadline
            time.sleep(0.1)
    finally:
        worker.kill()
        worker.wait(timeout=10)
    assert job()["period_start"] == MONTH


# Claiming and concurrency


def test_only_one_worker_can_claim_a_job():
    make_tenant()
    jobs = service()
    jobs.enqueue(MONTH)
    assert jobs.claim() is not None
    assert jobs.claim() is None
    assert job()["attempts"] == 1


def test_a_claim_skips_a_job_another_transaction_is_claiming():
    make_tenant()
    service().enqueue(MONTH)
    with worker_database.worker_db() as first, worker_database.worker_db() as second:
        assert JobRepository(first).claim(uuid.uuid4(), 60) is not None  # not committed
        second.execute(text("SET LOCAL lock_timeout = '2s'"))
        assert JobRepository(second).claim(uuid.uuid4(), 60) is None


def test_a_second_worker_skips_a_job_that_is_executing_even_if_its_lease_lapsed():
    make_tenant()
    started, release = threading.Event(), threading.Event()
    calls = []

    def slow(repository, claimed):
        calls.append(claimed["id"])
        started.set()
        assert release.wait(20)
        rollup_monthly_usage(repository, claimed)

    jobs = service(slow, lease_seconds=1)
    jobs.enqueue(MONTH)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(jobs.run_next)
        assert started.wait(10)
        time.sleep(1.2)  # The lease is now expired, but the row is still locked.
        assert service(slow).run_next() is False
        release.set()
        assert first.result(timeout=20) is True
    assert len(calls) == 1
    assert (job()["status"], job()["attempts"]) == ("completed", 1)


def test_concurrent_workers_process_every_job_exactly_once():
    tenants = [make_tenant(f"T{n}") for n in range(12)]
    handler = Recorder()
    service(handler).enqueue(MONTH)

    def drain(_):
        jobs = service(handler)
        while jobs.run_next():
            pass

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(drain, range(4)))

    assert len(handler.calls) == len(set(handler.calls)) == len(tenants)
    assert query("SELECT status, attempts, count(*) FROM background_jobs GROUP BY 1, 2") == [
        ("completed", 1, 12)
    ]
    assert len(rollups()) == 12


# Retries


def test_a_transient_failure_is_retried_after_its_delay_and_succeeds():
    make_tenant()
    handler = Recorder(failures=1)
    jobs = service(handler)
    jobs.enqueue(MONTH)

    assert jobs.run_next() is True
    row = job()
    assert (row["status"], row["attempts"]) == ("retrying", 1)
    assert row["last_error"] == "unexpected_error:ConnectionError"
    assert row["run_after"] - row["updated_at"] == timedelta(seconds=30)
    assert jobs.run_next() is False, "not due before the delay has passed"

    make_due()
    assert jobs.run_next() is True
    row = job()
    assert (row["status"], row["attempts"], row["last_error"]) == ("completed", 2, None)
    assert alerts() == [] and len(rollups()) == 1


def test_attempts_are_bounded_and_the_failure_raises_one_alert(caplog):
    make_tenant()
    handler = Recorder(failures=99)
    jobs = service(handler)
    jobs.enqueue(MONTH)

    delays = []
    with caplog.at_level(logging.INFO, logger="meterflow.worker"):
        for attempt in (1, 2, 3):
            make_due()
            assert jobs.run_next() is True
            row = job()
            assert row["attempts"] == attempt
            if attempt < 3:
                assert row["status"] == "retrying"
                delays.append((row["run_after"] - row["updated_at"]).total_seconds())
        make_due()
        assert jobs.run_next() is False

    assert delays == [30, 60]
    assert len(handler.calls) == 3
    assert job()["status"] == "failed"
    assert alerts() == [(job()["id"], 3, "unexpected_error:ConnectionError")]
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and errors[0].startswith("JOB_FAILED_ALERT ")
    for part in (str(job()["id"]), "attempts=3/3", "category=unexpected_error", "at="):
        assert part in errors[0]
    # The failing location is logged, but never the exception message.
    assert "CANARY" not in caplog.text and "hunter2" not in caplog.text
    assert "location=test_worker.py:" in caplog.text


def test_the_configured_attempt_limit_is_stored_on_the_job():
    make_tenant()
    jobs = service(always_fail, max_attempts=1)
    jobs.enqueue(MONTH)
    assert jobs.run_next() is True
    assert (job()["status"], job()["attempts"], job()["max_attempts"]) == ("failed", 1, 1)
    assert len(alerts()) == 1


def test_permanently_invalid_work_fails_at_once_without_retries():
    tenant = make_tenant()
    this_month = utc_now().date().replace(day=1)
    with pytest.raises(PermanentJobError):
        service().enqueue(this_month)
    rejected = cli("enqueue", "--month", f"{this_month:%Y-%m}")
    assert rejected.returncode == 2 and "period_not_closed" in rejected.stderr
    assert query("SELECT count(*) FROM background_jobs") == [(0,)]

    query(
        "INSERT INTO background_jobs (id, job_type, tenant_id, period_start, status,"
        " max_attempts, run_after, created_at, updated_at) VALUES (%s,"
        " 'monthly_usage_rollup', %s, %s, 'pending', 3, now(), now(), now())",
        (uuid.uuid4(), tenant, this_month),
    )
    assert service().run_next() is True
    assert (job()["status"], job()["attempts"]) == ("failed", 1)
    assert [a[1:] for a in alerts()] == [(1, "period_not_closed")]
    assert rollups() == []


def test_a_failed_handler_leaves_no_partial_effect():
    make_tenant()

    def write_then_fail(repository, claimed):
        rollup_monthly_usage(repository, claimed)
        raise RuntimeError("after the write")

    jobs = service(write_then_fail)
    jobs.enqueue(MONTH)
    jobs.run_next()
    assert rollups() == []
    assert job()["status"] == "retrying"


def test_a_real_database_error_is_recorded_by_sqlstate_and_recovers():
    make_tenant()
    jobs = service()
    jobs.enqueue(MONTH)
    query("REVOKE INSERT ON usage_rollups FROM meterflow_worker")
    try:
        assert jobs.run_next() is True
        assert (job()["status"], job()["last_error"]) == ("retrying", "database_error:42501")
    finally:
        query("GRANT INSERT ON usage_rollups TO meterflow_worker")
    make_due()
    assert jobs.run_next() is True
    assert job()["status"] == "completed"


# Crash recovery


def test_an_abandoned_job_is_reclaimed_after_its_lease_expires():
    make_tenant()
    jobs = service()
    jobs.enqueue(MONTH)
    jobs.claim()  # The worker dies before executing.
    assert jobs.run_next() is False, "the lease is still held"
    expire_lease()
    assert jobs.run_next() is True
    assert (job()["status"], job()["attempts"]) == ("completed", 2)
    assert len(rollups()) == 1 and alerts() == []


def test_a_worker_that_lost_its_lease_cannot_apply_the_job():
    make_tenant()
    handler = Recorder()
    jobs = service(handler)
    jobs.enqueue(MONTH)
    stale = jobs.claim()
    expire_lease()
    current = jobs.claim()

    jobs.execute(stale)
    jobs._record_failure(stale, "stale_report")
    assert handler.calls == []
    assert (job()["status"], job()["last_error"]) == ("running", None)

    jobs.execute(current)
    jobs.execute(current)
    assert len(handler.calls) == 1 and job()["status"] == "completed"


def test_a_crash_on_the_last_attempt_fails_the_job_with_an_alert():
    make_tenant()
    jobs = service(max_attempts=1)
    jobs.enqueue(MONTH)
    jobs.claim()
    expire_lease()
    assert jobs.run_next() is False
    assert jobs.run_next() is False
    assert (job()["status"], job()["attempts"], job()["last_error"]) == ("failed", 1, "lease_expired")
    assert [a[1:] for a in alerts()] == [(1, "lease_expired")]
    assert rollups() == []


def test_a_job_is_never_marked_failed_without_its_alert():
    make_tenant()
    jobs = service(always_fail, max_attempts=1)
    jobs.enqueue(MONTH)
    query("REVOKE INSERT ON job_alerts FROM meterflow_worker")
    try:
        with pytest.raises(Exception, match="job_alerts"):
            jobs.run_next()
        assert job()["status"] == "running" and alerts() == []
    finally:
        query("GRANT INSERT ON job_alerts TO meterflow_worker")
    expire_lease()
    jobs.run_next()
    assert job()["status"] == "failed" and len(alerts()) == 1


# Failure alerts


def test_the_alert_is_durable_single_and_free_of_sensitive_text():
    make_tenant()
    jobs = service(always_fail, max_attempts=1)
    jobs.enqueue(MONTH)
    jobs.run_next()
    job_id = job()["id"]

    # Recording the same failure again cannot add a second alert.
    with worker_database.worker_db() as db:
        JobRepository(db).mark_failed(job_id, "again")
        db.commit()

    worker_database._session_factory.cache_clear()  # as after a restart
    listed = cli("alerts")
    assert listed.returncode == 0, listed.stderr
    [alert] = [json.loads(line) for line in listed.stdout.splitlines()]
    assert alert["job_id"] == str(job_id)
    assert alert["category"] == "unexpected_error:RuntimeError"
    stored = str(query("SELECT * FROM job_alerts")) + str(query("SELECT * FROM background_jobs"))
    for secret in ("CANARY", "hunter2", "private", "postgresql://"):
        assert secret not in stored + listed.stdout


# Database permissions


def denied(url: str, sql: str) -> None:
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        query(sql, url=url)


def test_worker_role_is_unprivileged():
    assert query(
        "SELECT rolsuper, rolbypassrls, rolcreaterole, rolcreatedb, rolreplication, rolinherit"
        " FROM pg_roles WHERE rolname = 'meterflow_worker'"
    ) == [(False, False, False, False, False, False)]
    assert query("SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member"
                 " WHERE r.rolname = 'meterflow_worker'") == [(0,)]
    assert query(
        "SELECT relname, relrowsecurity FROM pg_class WHERE relname IN"
        " ('background_jobs', 'job_alerts', 'usage_rollups') ORDER BY 1"
    ) == [("background_jobs", True), ("job_alerts", True), ("usage_rollups", True)]


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO usage_events (id) VALUES (gen_random_uuid())",
        "UPDATE usage_events SET quantity = 1",
        "DELETE FROM usage_events",
        "SELECT * FROM usage_events",
        "SELECT id FROM usage_events",
        "SELECT metering_request_id FROM usage_events",
        "SELECT pricing_version FROM usage_events",
        "SELECT created_at FROM usage_events",
        "SELECT tenant_id, metering_request_id FROM usage_events",
        "SELECT * FROM subscriptions",
        "UPDATE subscriptions SET status = 'active'",
        "SELECT name FROM tenants",
        "UPDATE tenants SET status = 'active'",
        "SELECT * FROM tenant_api_keys",
        "SELECT * FROM metering_requests",
        "SELECT * FROM stripe_checkout_sessions",
        "SELECT * FROM stripe_webhook_events",
        "SELECT * FROM meterflow_tenant_contexts",
        "SELECT * FROM resolve_meterflow_api_key(repeat('a', 64)::char(64))",
        "DELETE FROM background_jobs",
        "UPDATE background_jobs SET max_attempts = 10",
        "UPDATE job_alerts SET category = 'x'",
        "DELETE FROM job_alerts",
        "DELETE FROM usage_rollups",
    ],
    ids=lambda sql: sql[:50],
)
def test_worker_role_cannot_go_beyond_its_job(sql):
    denied(WORKER_URL, sql)


@pytest.mark.parametrize("table", ["background_jobs", "job_alerts", "usage_rollups"])
@pytest.mark.parametrize("role", ["app", "billing"])
def test_other_runtime_roles_cannot_touch_job_tables(table, role):
    url = APP_URL if role == "app" else BILLING_URL
    if not url:
        pytest.skip("METERFLOW_TEST_BILLING_URL is not set.")
    for sql in (f"SELECT * FROM {table}", f"INSERT INTO {table} DEFAULT VALUES",
                f"DELETE FROM {table}"):
        denied(url, sql)


ROLLUP_COLUMNS = {
    "tenant_id", "occurred_at", "usage_type", "quantity", "input_tokens",
    "cached_input_tokens", "output_tokens", "reasoning_tokens", "cost_microusd",
}


def test_worker_reads_exactly_the_usage_columns_the_rollup_needs():
    granted = query(
        "SELECT attname FROM pg_attribute WHERE attrelid = 'usage_events'::regclass"
        " AND attnum > 0 AND NOT attisdropped"
        " AND has_column_privilege('meterflow_worker', attrelid, attnum, 'SELECT')"
    )
    assert {name for (name,) in granted} == ROLLUP_COLUMNS
    assert query("SELECT has_table_privilege('meterflow_worker', 'usage_events', 'SELECT')") == [(False,)]
    assert query(f"SELECT {', '.join(sorted(ROLLUP_COLUMNS))} FROM usage_events", url=WORKER_URL) == []


def test_public_has_no_table_privileges():
    assert query(
        "SELECT table_name FROM information_schema.role_table_grants"
        " WHERE grantee = 'PUBLIC' AND table_schema = 'public'"
    ) == []


def test_the_app_role_still_sees_no_tenant_data_without_a_context():
    add_usage(make_tenant(), "api_call", 1)
    assert query("SELECT count(*) FROM usage_events", url=APP_URL) == [(0,)]


def test_the_worker_refuses_to_run_as_another_role(monkeypatch):
    monkeypatch.setattr(worker_settings, "worker_database_url", "postgresql+psycopg://" + plain(APP_URL)[13:])
    with pytest.raises(RuntimeError, match="meterflow_worker"):
        service().run_next()


# The continuous loop: scheduling and processing fail independently


def run_loop(monkeypatch, jobs: JobService, cycles: int, on_sleep=None) -> None:
    """Drive the real run_forever on a fake clock, then stop it as Ctrl+C would."""
    clock, sleeps = [0.0], [0]

    def sleep(seconds):
        clock[0] += seconds
        sleeps[0] += 1
        if on_sleep:
            on_sleep(sleeps[0])
        if sleeps[0] >= cycles:
            raise KeyboardInterrupt

    monkeypatch.setattr(worker_cli, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
    with pytest.raises(KeyboardInterrupt):
        worker_cli.run_forever(jobs)


@pytest.fixture
def scheduling_denied():
    """Break only the scheduler: it reads tenants.id, job processing does not."""

    def restore():
        query("GRANT SELECT (id) ON tenants TO meterflow_worker")

    def revoke():
        query("REVOKE SELECT (id) ON tenants FROM meterflow_worker")

    yield SimpleNamespace(revoke=revoke, restore=restore)
    restore()


def schedule_errors(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("worker_schedule_error")]


def test_a_queued_job_runs_even_when_scheduling_is_denied(monkeypatch, caplog, scheduling_denied):
    make_tenant()
    jobs = service()
    jobs.enqueue(MONTH)
    scheduling_denied.revoke()

    run_loop(monkeypatch, jobs, cycles=3)

    assert (job()["status"], job()["attempts"]) == ("completed", 1)
    assert len(rollups()) == 1 and alerts() == []
    [error] = schedule_errors(caplog)
    assert "category=database_error:42501" in error
    for leaked in ("permission denied", "INSERT", "tenants", "postgresql"):
        assert leaked not in caplog.text


def test_a_failed_schedule_is_retried_at_the_next_interval(monkeypatch, caplog, scheduling_denied):
    make_tenant()
    scheduling_denied.revoke()

    def restore_after_80_seconds(sleeps):
        if sleeps == 40:
            scheduling_denied.restore()

    run_loop(monkeypatch, service(), cycles=100, on_sleep=restore_after_80_seconds)

    assert len(schedule_errors(caplog)) == 2, "tried at 0s and 60s, not on every poll"
    assert (job()["status"], job()["period_start"]) == ("completed", MONTH)


def test_retries_and_the_alert_still_work_while_scheduling_is_denied(monkeypatch, scheduling_denied):
    make_tenant()
    handler = Recorder(failures=99)
    jobs = service(handler, retry_base_seconds=0)
    jobs.enqueue(MONTH)
    scheduling_denied.revoke()

    run_loop(monkeypatch, jobs, cycles=3)

    assert len(handler.calls) == 3
    assert (job()["status"], job()["attempts"]) == ("failed", 3)
    assert [a[1:] for a in alerts()] == [(3, "unexpected_error:ConnectionError")]


def test_an_unreachable_database_completes_nothing_and_the_loop_keeps_trying(monkeypatch, caplog):
    make_tenant()
    service().enqueue(MONTH)
    monkeypatch.setattr(
        worker_settings,
        "worker_database_url",
        "postgresql+psycopg://meterflow_worker:not-a-real-password@127.0.0.1:1/x_test?connect_timeout=2",
    )

    run_loop(monkeypatch, service(), cycles=3)

    assert (job()["status"], job()["attempts"]) == ("pending", 0)
    assert rollups() == [] and alerts() == []
    assert len([r for r in caplog.records if r.getMessage().startswith("worker_database_error")]) == 3
    assert "not-a-real-password" not in caplog.text


def test_a_connection_lost_mid_job_is_not_reported_as_completed():
    make_tenant()

    def lose_connection(repository, claimed):
        rollup_monthly_usage(repository, claimed)
        repository.db.execute(text("SELECT pg_terminate_backend(pg_backend_pid())"))

    jobs = service(lose_connection)
    jobs.enqueue(MONTH)
    assert jobs.run_next() is True
    assert job()["status"] == "retrying" and job()["completed_at"] is None
    assert rollups() == []


class StubJobs:
    def __init__(self, enqueue=None, run_next=None):
        self.errors = {"enqueue": enqueue, "run_next": run_next}

    def enqueue(self, month):
        if self.errors["enqueue"]:
            raise self.errors["enqueue"]
        return 0

    def run_next(self):
        if self.errors["run_next"]:
            raise self.errors["run_next"]
        return False


@pytest.mark.parametrize("step", ["enqueue", "run_next"])
@pytest.mark.parametrize("error", [KeyboardInterrupt, SystemExit, RuntimeError])
def test_shutdown_and_programming_errors_are_not_swallowed(step, error):
    with pytest.raises(error):
        worker_cli.run_forever(StubJobs(**{step: error()}))


def test_ctrl_c_stops_the_run_command_cleanly(monkeypatch):
    def interrupted(jobs):
        raise KeyboardInterrupt

    monkeypatch.setattr(worker_cli, "run_forever", interrupted)
    assert worker_cli.main(["run"]) == 0


# A frozen worker


def test_a_frozen_worker_loses_its_lock_and_cannot_overwrite_the_new_result(monkeypatch):
    make_tenant()
    monkeypatch.setattr(worker_settings, "worker_lease_seconds", 1)
    worker_database._session_factory.cache_clear()
    started, release = threading.Event(), threading.Event()

    def frozen(repository, claimed):
        started.set()  # Now idle inside its transaction, holding the row lock.
        assert release.wait(30)
        rollup_monthly_usage(repository, claimed)

    jobs = service(frozen, lease_seconds=1)
    jobs.enqueue(MONTH)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(jobs.run_next)
            assert started.wait(10)
            deadline = time.monotonic() + 20
            while not service().run_next():
                assert time.monotonic() < deadline
                time.sleep(0.2)
            computed = query("SELECT computed_at FROM usage_rollups")
            release.set()
            assert first.result(timeout=20) is True
    finally:
        release.set()
        worker_database._session_factory.cache_clear()
    assert (job()["status"], job()["attempts"], job()["last_error"]) == ("completed", 2, None)
    assert query("SELECT computed_at FROM usage_rollups") == computed
    assert alerts() == []


# Reading stored rollups


def listed_rollups(*args: str) -> list[dict]:
    done = cli("rollups", *args)
    assert done.returncode == 0, done.stderr
    return [json.loads(line) for line in done.stdout.splitlines()]


def stored_state() -> str:
    return str([query(f"SELECT xmin, * FROM {t} ORDER BY 2") for t in ("background_jobs", "job_alerts", "usage_rollups")])


def test_rollups_lists_every_tenant_and_marks_unknown_cost():
    priced, unpriced = make_tenant("A"), make_tenant("B")
    add_usage(priced, "api_call", 2, occurred_at=MONTH_START)
    add_usage(priced, "ai_token", 30, tokens=(12, 2, 18, 4), cost_microusd=200,
              pricing_version="v", occurred_at=MONTH_START)
    add_usage(unpriced, "ai_token", 30, tokens=(30, 0, 0, 0), cost_microusd=50,
              pricing_version="v", occurred_at=MONTH_START)
    add_usage(unpriced, "ai_token", 7, occurred_at=MONTH_START)
    jobs = service()
    jobs.enqueue(MONTH)
    while jobs.run_next():
        pass
    before = stored_state()

    rows = {row["tenant_id"]: row for row in listed_rollups("--month", f"{MONTH:%Y-%m}")}

    assert set(rows) == {str(priced), str(unpriced)}
    first, second = rows[str(priced)], rows[str(unpriced)]
    assert (first["month"], first["api_calls"], first["ai_tokens"]) == (f"{MONTH:%Y-%m}", 2, 30)
    assert (first["total_cost_microusd"], first["known_cost_microusd"], first["unpriced_events"]) == (202, 202, 0)
    assert (second["total_cost_microusd"], second["known_cost_microusd"], second["unpriced_events"]) == (None, 50, 1)
    assert first["computed_at"].endswith("Z")
    assert stored_state() == before


def test_rollups_for_a_month_without_any_is_empty_and_writes_nothing():
    make_tenant()
    before = stored_state()
    assert listed_rollups("--month", "2001-01") == []
    assert listed_rollups() == []
    assert stored_state() == before


@pytest.mark.parametrize("month", ["2026-13", "november", "2026-11-01", "1 OR 1=1"])
def test_rollups_rejects_an_invalid_month(month):
    done = cli("rollups", "--month", month)
    assert done.returncode == 2 and "expected YYYY-MM" in done.stderr and done.stdout == ""


def test_the_rollup_listing_runs_in_a_read_only_transaction():
    with worker_database.worker_db() as db:
        JobRepository(db).rollups(MONTH)
        assert db.execute(text("SHOW transaction_read_only")).scalar_one() == "on"


# Worker settings stay out of the API


@pytest.mark.parametrize(("module", "starts"), [("app.main", True), ("app.worker", False)])
def test_a_bad_worker_setting_stops_the_worker_but_not_the_api(module, starts):
    done = subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        cwd=ROOT,
        env={**os.environ, "DATABASE_URL": APP_URL, "WORKER_MAX_ATTEMPTS": "0"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert (done.returncode == 0) is starts, done.stderr
