"""Queries executed as meterflow_worker.

All scheduling times come from the database clock, so several workers on
different machines agree on what is due and which lease has expired.
"""

import uuid
from datetime import date, datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

ROLLUP = "monthly_usage_rollup"


class JobRepository:
    def __init__(self, db: Session):
        self.db = db

    def _execute(self, sql: str, **params):
        return self.db.execute(text(sql), params)

    # Enqueue

    def enqueue_rollups(
        self, period_start: date, max_attempts: int, tenant_id: uuid.UUID | None = None
    ) -> int:
        """Add the missing jobs for one month; existing ones are left untouched."""
        return self._execute(
            """
            INSERT INTO background_jobs
                (id, job_type, tenant_id, period_start, status, max_attempts,
                 run_after, created_at, updated_at)
            SELECT gen_random_uuid(), :job_type, id, :period_start, 'pending', :max_attempts,
                   now(), now(), now()
            FROM tenants
            WHERE CAST(:tenant_id AS uuid) IS NULL OR id = CAST(:tenant_id AS uuid)
            ON CONFLICT (job_type, tenant_id, period_start) DO NOTHING
            """,
            job_type=ROLLUP,
            period_start=period_start,
            max_attempts=max_attempts,
            tenant_id=tenant_id,
        ).rowcount

    # Claim

    def lock_exhausted_lease(self):
        """A job whose worker vanished during its last permitted attempt."""
        return self._execute(
            """
            SELECT * FROM background_jobs
            WHERE status = 'running' AND lease_expires_at <= now() AND attempts >= max_attempts
            ORDER BY lease_expires_at
            FOR UPDATE SKIP LOCKED
            LIMIT 1
            """
        ).mappings().first()

    def claim(self, lease_token: uuid.UUID, lease_seconds: float):
        """Take one due job; SKIP LOCKED keeps concurrent workers apart."""
        return self._execute(
            """
            UPDATE background_jobs
            SET status = 'running',
                attempts = attempts + 1,
                lease_token = :lease_token,
                lease_expires_at = now() + make_interval(secs => :lease_seconds),
                updated_at = now()
            WHERE id = (
                SELECT id FROM background_jobs
                WHERE (status IN ('pending', 'retrying') AND run_after <= now())
                   OR (status = 'running' AND lease_expires_at <= now()
                       AND attempts < max_attempts)
                ORDER BY run_after, created_at, id
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            RETURNING *
            """,
            lease_token=lease_token,
            lease_seconds=lease_seconds,
        ).mappings().first()

    def lock_owned(self, job_id: uuid.UUID, lease_token: uuid.UUID):
        """Lock the job only while this claim still owns it (fencing)."""
        return self._execute(
            """
            SELECT * FROM background_jobs
            WHERE id = :job_id AND status = 'running' AND lease_token = :lease_token
            FOR UPDATE
            """,
            job_id=job_id,
            lease_token=lease_token,
        ).mappings().first()

    def limit_statement_time(self, seconds: float) -> None:
        self._execute(
            "SELECT set_config('statement_timeout', :value, true)",
            value=f"{int(seconds * 1000)}ms",
        )

    # Outcomes

    def mark_completed(self, job_id: uuid.UUID) -> None:
        self._execute(
            """
            UPDATE background_jobs
            SET status = 'completed', lease_token = NULL, lease_expires_at = NULL,
                last_error = NULL, updated_at = now(), completed_at = now()
            WHERE id = :job_id
            """,
            job_id=job_id,
        )

    def mark_retrying(self, job_id: uuid.UUID, category: str, delay_seconds: float) -> None:
        self._execute(
            """
            UPDATE background_jobs
            SET status = 'retrying', lease_token = NULL, lease_expires_at = NULL,
                last_error = :category,
                run_after = now() + make_interval(secs => :delay_seconds),
                updated_at = now()
            WHERE id = :job_id
            """,
            job_id=job_id,
            category=category,
            delay_seconds=delay_seconds,
        )

    def mark_failed(self, job_id: uuid.UUID, category: str) -> None:
        """Fail the job and record its alert in the caller's transaction."""
        self._execute(
            """
            UPDATE background_jobs
            SET status = 'failed', lease_token = NULL, lease_expires_at = NULL,
                last_error = :category, updated_at = now()
            WHERE id = :job_id
            """,
            job_id=job_id,
            category=category,
        )
        self._execute(
            """
            INSERT INTO job_alerts
                (id, job_id, job_type, tenant_id, period_start, attempts, category, created_at)
            SELECT gen_random_uuid(), id, job_type, tenant_id, period_start, attempts,
                   :category, now()
            FROM background_jobs WHERE id = :job_id
            ON CONFLICT (job_id) DO NOTHING
            """,
            job_id=job_id,
            category=category,
        )

    # The job's business effect

    def upsert_usage_rollup(
        self, tenant_id: uuid.UUID, period_start: date, start: datetime, end: datetime
    ) -> None:
        """Total one tenant's month in a single statement (one snapshot).

        Counts and known cost follow GET /usage: unpriced events are counted,
        never treated as free. Pricing versions are not stored.
        """
        self._execute(
            """
            INSERT INTO usage_rollups
                (tenant_id, period_start, api_calls, ai_tokens, input_tokens,
                 cached_input_tokens, output_tokens, reasoning_tokens,
                 known_cost_microusd, priced_events, unpriced_events, computed_at)
            SELECT :tenant_id, :period_start,
                coalesce(sum(quantity) FILTER (WHERE usage_type = 'api_call'), 0),
                coalesce(sum(quantity) FILTER (WHERE usage_type = 'ai_token'), 0),
                coalesce(sum(input_tokens), 0),
                coalesce(sum(cached_input_tokens), 0),
                coalesce(sum(output_tokens), 0),
                coalesce(sum(reasoning_tokens), 0),
                coalesce(sum(cost_microusd) FILTER (WHERE usage_type = 'ai_token'), 0),
                count(cost_microusd) FILTER (WHERE usage_type = 'ai_token'),
                count(*) FILTER (WHERE usage_type = 'ai_token' AND cost_microusd IS NULL),
                now()
            FROM usage_events
            WHERE tenant_id = :tenant_id AND occurred_at >= :start AND occurred_at < :end
            ON CONFLICT (tenant_id, period_start) DO UPDATE SET
                api_calls = EXCLUDED.api_calls,
                ai_tokens = EXCLUDED.ai_tokens,
                input_tokens = EXCLUDED.input_tokens,
                cached_input_tokens = EXCLUDED.cached_input_tokens,
                output_tokens = EXCLUDED.output_tokens,
                reasoning_tokens = EXCLUDED.reasoning_tokens,
                known_cost_microusd = EXCLUDED.known_cost_microusd,
                priced_events = EXCLUDED.priced_events,
                unpriced_events = EXCLUDED.unpriced_events,
                computed_at = EXCLUDED.computed_at
            """,
            tenant_id=tenant_id,
            period_start=period_start,
            start=start,
            end=end,
        )

    # Inspection

    def rollups(self, period_start: date) -> list:
        """Every tenant's stored totals for one month, for an operator."""
        self._execute("SET TRANSACTION READ ONLY")
        return list(
            self._execute(
                """
                SELECT tenant_id, to_char(period_start, 'YYYY-MM') AS month, api_calls,
                       ai_tokens, input_tokens, cached_input_tokens, output_tokens,
                       reasoning_tokens,
                       CASE WHEN unpriced_events = 0 THEN known_cost_microusd END
                           AS total_cost_microusd,
                       known_cost_microusd, priced_events, unpriced_events,
                       to_char(computed_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')
                           AS computed_at
                FROM usage_rollups WHERE period_start = :period_start ORDER BY tenant_id
                """,
                period_start=period_start,
            ).mappings()
        )

    def jobs(self) -> list:
        return list(
            self._execute(
                """
                SELECT id, job_type, tenant_id, period_start, status, attempts, max_attempts,
                       run_after, last_error, completed_at
                FROM background_jobs ORDER BY created_at, id
                """
            ).mappings()
        )

    def alerts(self) -> list:
        return list(
            self._execute(
                """
                SELECT job_id, job_type, tenant_id, period_start, attempts, category, created_at
                FROM job_alerts ORDER BY created_at, job_id
                """
            ).mappings()
        )
