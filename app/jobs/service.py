"""Job lifecycle: pending -> running -> completed | retrying | failed.

An attempt is counted when a job is claimed, so a crashed worker uses one up.
The business effect and `completed` commit together, and `failed` commits
together with its alert. Only the claim that still holds the lease may write.
"""

import logging
import traceback
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy.exc import DBAPIError

from app.jobs.db import worker_db
from app.jobs.repository import JobRepository
from app.services import month_window, utc_now

logger = logging.getLogger("meterflow.worker")

# A month is rolled up only after it has been closed for this long, so requests
# still committing around midnight are included.
CLOSE_GRACE = timedelta(hours=1)


class PermanentJobError(Exception):
    """Invalid work that no retry can fix. `category` must be safe to store."""

    def __init__(self, category: str):
        super().__init__(category)
        self.category = category


def period_bounds(period_start: date, now: datetime) -> tuple[datetime, datetime]:
    start, end = month_window(datetime(period_start.year, period_start.month, 1, tzinfo=timezone.utc))
    if end + CLOSE_GRACE > now:
        raise PermanentJobError("period_not_closed")
    return start, end


def previous_month(now: datetime) -> date:
    """The latest month that is already closed."""
    closed = now - CLOSE_GRACE
    return (closed.replace(day=1) - timedelta(days=1)).date().replace(day=1)


def retry_delay(attempt: int, base_seconds: float) -> float:
    """Exponential backoff after the given failed attempt: base, 2x, 4x ..."""
    return base_seconds * 2 ** (attempt - 1)


def rollup_monthly_usage(repository: JobRepository, job) -> None:
    start, end = period_bounds(job["period_start"], utc_now())
    repository.upsert_usage_rollup(job["tenant_id"], job["period_start"], start, end)


def _location(exc: Exception) -> str:
    """Where in this project it failed: file, line and function, never the message."""
    frames = traceback.extract_tb(exc.__traceback__)
    own = [frame for frame in frames if "site-packages" not in frame.filename]
    return " <- ".join(
        f"{Path(frame.filename).name}:{frame.lineno} {frame.name}" for frame in reversed(own[-3:])
    )


def error_category(exc: Exception) -> str:
    """A description that cannot carry SQL, parameters, URLs or payloads."""
    if isinstance(exc, DBAPIError):
        sqlstate = getattr(exc.orig, "sqlstate", None)
        return f"database_error:{sqlstate or 'no_sqlstate'}"
    return f"unexpected_error:{type(exc).__name__}"[:80]


class JobService:
    def __init__(
        self,
        *,
        max_attempts: int = 3,
        retry_base_seconds: float = 5,
        lease_seconds: float = 60,
        handler=rollup_monthly_usage,
    ):
        self.max_attempts = max_attempts
        self.retry_base_seconds = retry_base_seconds
        self.lease_seconds = lease_seconds
        self.handler = handler

    def enqueue(self, period_start: date, tenant_id: uuid.UUID | None = None) -> int:
        period_bounds(period_start, utc_now())
        with worker_db() as db:
            added = JobRepository(db).enqueue_rollups(
                period_start.replace(day=1), self.max_attempts, tenant_id
            )
            db.commit()
        return added

    def run_next(self) -> bool:
        """Process at most one job. False means nothing is due."""
        self._fail_exhausted_leases()
        job = self.claim()
        if job is None:
            return False
        self.execute(job)
        return True

    def claim(self):
        with worker_db() as db:
            job = JobRepository(db).claim(uuid.uuid4(), self.lease_seconds)
            db.commit()
        if job is not None:
            logger.info(
                "job_claimed job_id=%s attempt=%s/%s",
                job["id"], job["attempts"], job["max_attempts"],
            )
        return job

    def execute(self, job) -> None:
        try:
            with worker_db() as db:
                repository = JobRepository(db)
                if repository.lock_owned(job["id"], job["lease_token"]) is None:
                    logger.warning("job_lease_lost job_id=%s", job["id"])
                    return
                repository.limit_statement_time(self.lease_seconds)
                self.handler(repository, job)
                repository.mark_completed(job["id"])
                db.commit()
        except PermanentJobError as exc:
            self._record_failure(job, exc.category, permanent=True)
        except Exception as exc:
            # Not swallowed: it is logged, stored on the job and, when attempts
            # run out, raised as an alert. The message is left out on purpose.
            logger.warning(
                "job_error job_id=%s category=%s location=%s", job["id"], error_category(exc), _location(exc)
            )
            self._record_failure(job, error_category(exc))
        else:
            logger.info("job_completed job_id=%s attempt=%s", job["id"], job["attempts"])

    def _record_failure(self, job, category: str, permanent: bool = False) -> None:
        with worker_db() as db:
            repository = JobRepository(db)
            current = repository.lock_owned(job["id"], job["lease_token"])
            if current is None:
                logger.warning("job_lease_lost job_id=%s", job["id"])
                return
            attempts = current["attempts"]
            if permanent or attempts >= current["max_attempts"]:
                repository.mark_failed(job["id"], category)
                db.commit()
                self._log_alert(current, category)
                return
            delay = retry_delay(attempts, self.retry_base_seconds)
            repository.mark_retrying(job["id"], category, delay)
            db.commit()
        logger.warning(
            "job_retry_scheduled job_id=%s attempt=%s/%s category=%s delay_seconds=%s",
            job["id"], attempts, job["max_attempts"], category, delay,
        )

    def _fail_exhausted_leases(self) -> None:
        while True:
            with worker_db() as db:
                repository = JobRepository(db)
                job = repository.lock_exhausted_lease()
                if job is None:
                    return
                repository.mark_failed(job["id"], "lease_expired")
                db.commit()
            self._log_alert(job, "lease_expired")

    @staticmethod
    def _log_alert(job, category: str) -> None:
        logger.error(
            "JOB_FAILED_ALERT job_id=%s job_type=%s tenant_id=%s period=%s attempts=%s/%s "
            "category=%s at=%s",
            job["id"], job["job_type"], job["tenant_id"], job["period_start"],
            job["attempts"], job["max_attempts"], category, utc_now().isoformat(),
        )

    def jobs(self) -> list:
        with worker_db() as db:
            return JobRepository(db).jobs()

    def rollups(self, period_start: date) -> list:
        with worker_db() as db:
            return JobRepository(db).rollups(period_start.replace(day=1))

    def alerts(self) -> list:
        with worker_db() as db:
            return JobRepository(db).alerts()
