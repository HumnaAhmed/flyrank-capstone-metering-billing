"""Background jobs, failure alerts, monthly usage rollups and meterflow_worker.

Forward-only: dropping these tables would discard job history, failure alerts
and stored rollups. Existing tables, data and the grants of other roles are not
changed; two SELECT-only policies are added for the new role.
"""

from alembic import op


revision = "20261225_0005"
down_revision = "20261220_0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    DO $$ BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meterflow_worker') THEN
            CREATE ROLE meterflow_worker LOGIN;
        END IF;
    END $$;
    ALTER ROLE meterflow_worker LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
        NOINHERIT NOREPLICATION NOBYPASSRLS;
    """)
    op.execute("""
    CREATE TABLE background_jobs (
        id UUID PRIMARY KEY,
        job_type VARCHAR(40) NOT NULL CHECK (job_type IN ('monthly_usage_rollup')),
        tenant_id UUID NOT NULL REFERENCES tenants(id),
        period_start DATE NOT NULL CHECK (EXTRACT(DAY FROM period_start) = 1),
        status VARCHAR(16) NOT NULL
            CHECK (status IN ('pending', 'running', 'retrying', 'completed', 'failed')),
        attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
        max_attempts INTEGER NOT NULL CHECK (max_attempts BETWEEN 1 AND 10),
        run_after TIMESTAMPTZ NOT NULL,
        lease_token UUID,
        lease_expires_at TIMESTAMPTZ,
        last_error VARCHAR(80),
        created_at TIMESTAMPTZ NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL,
        completed_at TIMESTAMPTZ,
        UNIQUE (job_type, tenant_id, period_start),
        CHECK (attempts <= max_attempts),
        CHECK ((status = 'running') = (lease_token IS NOT NULL)),
        CHECK ((status = 'running') = (lease_expires_at IS NOT NULL))
    );
    CREATE INDEX background_jobs_due ON background_jobs(run_after)
        WHERE status IN ('pending', 'retrying');
    CREATE INDEX background_jobs_leases ON background_jobs(lease_expires_at)
        WHERE status = 'running';

    CREATE TABLE job_alerts (
        id UUID PRIMARY KEY,
        job_id UUID NOT NULL UNIQUE REFERENCES background_jobs(id) ON DELETE CASCADE,
        job_type VARCHAR(40) NOT NULL,
        tenant_id UUID NOT NULL REFERENCES tenants(id),
        period_start DATE NOT NULL,
        attempts INTEGER NOT NULL,
        category VARCHAR(80) NOT NULL,
        created_at TIMESTAMPTZ NOT NULL
    );

    CREATE TABLE usage_rollups (
        tenant_id UUID NOT NULL REFERENCES tenants(id),
        period_start DATE NOT NULL,
        api_calls BIGINT NOT NULL,
        ai_tokens BIGINT NOT NULL,
        input_tokens BIGINT NOT NULL,
        cached_input_tokens BIGINT NOT NULL,
        output_tokens BIGINT NOT NULL,
        reasoning_tokens BIGINT NOT NULL,
        known_cost_microusd BIGINT NOT NULL,
        priced_events BIGINT NOT NULL,
        unpriced_events BIGINT NOT NULL,
        computed_at TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (tenant_id, period_start)
    );
    """)
    op.execute("""
    ALTER TABLE background_jobs ENABLE ROW LEVEL SECURITY;
    ALTER TABLE job_alerts ENABLE ROW LEVEL SECURITY;
    ALTER TABLE usage_rollups ENABLE ROW LEVEL SECURITY;
    CREATE POLICY worker_job_access ON background_jobs
        TO meterflow_worker USING (true) WITH CHECK (true);
    CREATE POLICY worker_alert_access ON job_alerts
        TO meterflow_worker USING (true) WITH CHECK (true);
    CREATE POLICY worker_rollup_access ON usage_rollups
        TO meterflow_worker USING (true) WITH CHECK (true);
    CREATE POLICY worker_tenant_read ON tenants
        FOR SELECT TO meterflow_worker USING (true);
    CREATE POLICY worker_usage_read ON usage_events
        FOR SELECT TO meterflow_worker USING (true);
    """)
    op.execute("""
    DO $$
    BEGIN
        EXECUTE format('GRANT CONNECT ON DATABASE %I TO meterflow_worker', current_database());
    END $$;
    REVOKE ALL ON background_jobs, job_alerts, usage_rollups
        FROM PUBLIC, meterflow_app, meterflow_billing;
    GRANT USAGE ON SCHEMA public TO meterflow_worker;
    GRANT SELECT (id) ON tenants TO meterflow_worker;
    GRANT SELECT ON usage_events TO meterflow_worker;
    GRANT SELECT, INSERT ON background_jobs, job_alerts, usage_rollups TO meterflow_worker;
    GRANT UPDATE (status, attempts, run_after, lease_token, lease_expires_at, last_error,
        updated_at, completed_at) ON background_jobs TO meterflow_worker;
    GRANT UPDATE (api_calls, ai_tokens, input_tokens, cached_input_tokens, output_tokens,
        reasoning_tokens, known_cost_microusd, priced_events, unpriced_events, computed_at)
        ON usage_rollups TO meterflow_worker;
    -- The PUBLIC-wide tenant policies call this function, so any role that reads
    -- those tables needs it. For the worker it always returns NULL: it cannot
    -- establish a tenant context.
    GRANT EXECUTE ON FUNCTION meterflow_current_tenant() TO meterflow_worker;
    """)


def downgrade() -> None:
    raise NotImplementedError(
        "Forward-only: downgrading would discard job history, failure alerts and usage rollups."
    )
