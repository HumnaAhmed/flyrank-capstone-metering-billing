"""Phase 2 core metering tables."""

from alembic import op


revision = "20261214_0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    DO $$ BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meterflow_app') THEN
            CREATE ROLE meterflow_app LOGIN NOSUPERUSER NOCREATEDB
                NOCREATEROLE NOREPLICATION NOBYPASSRLS;
        END IF;
    END $$;
    """)
    op.execute("""
    ALTER ROLE meterflow_app NOSUPERUSER NOCREATEDB
        NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    """)
    op.execute("""
    CREATE TABLE tenants (
        id UUID PRIMARY KEY, name VARCHAR(200) NOT NULL,
        status VARCHAR(20) NOT NULL CHECK (status IN ('active', 'suspended')),
        created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL
    );
    CREATE TABLE plans (
        id UUID PRIMARY KEY, code VARCHAR(20) NOT NULL UNIQUE CHECK (code IN ('free', 'pro')),
        name VARCHAR(80) NOT NULL,
        monthly_api_call_limit BIGINT NOT NULL CHECK (monthly_api_call_limit > 0),
        monthly_ai_token_limit BIGINT NOT NULL CHECK (monthly_ai_token_limit > 0),
        active BOOLEAN NOT NULL, created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL
    );
    """)
    op.execute("""
    CREATE TABLE subscriptions (
        id UUID PRIMARY KEY, tenant_id UUID NOT NULL REFERENCES tenants(id),
        plan_id UUID NOT NULL REFERENCES plans(id),
        status VARCHAR(24) NOT NULL CHECK (status IN (
            'active','trialing','past_due','unpaid','incomplete','incomplete_expired','canceled','paused')),
        stripe_customer_id VARCHAR(255) UNIQUE, stripe_subscription_id VARCHAR(255) UNIQUE,
        current_period_start TIMESTAMPTZ, current_period_end TIMESTAMPTZ, ended_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL,
        CHECK (current_period_end IS NULL OR current_period_start IS NULL OR current_period_end > current_period_start)
    );
    CREATE UNIQUE INDEX subscriptions_one_current_per_tenant
        ON subscriptions(tenant_id) WHERE ended_at IS NULL;
    CREATE INDEX subscriptions_tenant_status ON subscriptions(tenant_id, status);
    """)
    op.execute("""
    CREATE TABLE tenant_api_keys (
        id UUID PRIMARY KEY, tenant_id UUID NOT NULL REFERENCES tenants(id),
        name VARCHAR(100), key_prefix VARCHAR(16) NOT NULL,
        key_hash CHAR(64) NOT NULL UNIQUE, created_at TIMESTAMPTZ NOT NULL,
        last_used_at TIMESTAMPTZ, revoked_at TIMESTAMPTZ
    );
    CREATE INDEX tenant_api_keys_tenant_revoked ON tenant_api_keys(tenant_id, revoked_at);
    """)
    op.execute("""
    CREATE TABLE meterflow_tenant_contexts (
        backend_pid INTEGER NOT NULL,
        transaction_id XID8 NOT NULL,
        tenant_id UUID NOT NULL REFERENCES tenants(id),
        PRIMARY KEY (backend_pid, transaction_id)
    );
    REVOKE ALL ON meterflow_tenant_contexts FROM PUBLIC, meterflow_app;
    """)
    op.execute("""
    CREATE TABLE metering_requests (
        id UUID PRIMARY KEY, tenant_id UUID NOT NULL REFERENCES tenants(id),
        idempotency_key VARCHAR(255) NOT NULL, request_hash CHAR(64) NOT NULL,
        status VARCHAR(16) NOT NULL CHECK (status IN ('processing','completed')),
        response_status SMALLINT, response_body JSONB,
        created_at TIMESTAMPTZ NOT NULL, completed_at TIMESTAMPTZ,
        UNIQUE (tenant_id, idempotency_key), UNIQUE (tenant_id, id)
    );
    CREATE INDEX metering_requests_tenant_created ON metering_requests(tenant_id, created_at);
    """)
    op.execute("""
    CREATE TABLE usage_events (
        id UUID PRIMARY KEY, tenant_id UUID NOT NULL REFERENCES tenants(id),
        metering_request_id UUID NOT NULL,
        usage_type VARCHAR(20) NOT NULL CHECK (usage_type IN ('api_call','ai_token')),
        quantity BIGINT NOT NULL CHECK (quantity > 0),
        input_tokens BIGINT, cached_input_tokens BIGINT, output_tokens BIGINT, reasoning_tokens BIGINT,
        cost_microusd BIGINT CHECK (cost_microusd IS NULL OR cost_microusd >= 0),
        pricing_version VARCHAR(80), occurred_at TIMESTAMPTZ NOT NULL, created_at TIMESTAMPTZ NOT NULL,
        UNIQUE (metering_request_id, usage_type),
        FOREIGN KEY (tenant_id, metering_request_id) REFERENCES metering_requests(tenant_id, id),
        CHECK (
            (usage_type = 'api_call' AND input_tokens IS NULL AND cached_input_tokens IS NULL
             AND output_tokens IS NULL AND reasoning_tokens IS NULL)
            OR
            (usage_type = 'ai_token' AND input_tokens IS NOT NULL AND cached_input_tokens IS NOT NULL
             AND output_tokens IS NOT NULL AND reasoning_tokens IS NOT NULL
             AND cached_input_tokens >= 0 AND cached_input_tokens <= input_tokens
             AND reasoning_tokens >= 0 AND reasoning_tokens <= output_tokens
             AND quantity = input_tokens + output_tokens)
        )
    );
    CREATE INDEX usage_events_tenant_type_time ON usage_events(tenant_id, usage_type, occurred_at);
    CREATE INDEX usage_events_tenant_time ON usage_events(tenant_id, occurred_at);
    """)
    op.execute("""
    INSERT INTO plans (id, code, name, monthly_api_call_limit, monthly_ai_token_limit,
                       active, created_at, updated_at)
    VALUES
      ('00000000-0000-0000-0000-000000000001','free','Free',1000,100000,true,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP),
      ('00000000-0000-0000-0000-000000000002','pro','Pro',100000,10000000,true,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP);
    """)
    op.execute("""
    CREATE FUNCTION meterflow_current_tenant()
    RETURNS UUID
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = pg_catalog, public
    AS $$
        SELECT context.tenant_id
        FROM public.meterflow_tenant_contexts AS context
        WHERE context.backend_pid = pg_backend_pid()
          AND context.transaction_id = pg_current_xact_id()
        LIMIT 1
    $$;
    CREATE FUNCTION clear_meterflow_tenant_context()
    RETURNS VOID
    LANGUAGE plpgsql VOLATILE SECURITY DEFINER
    SET search_path = pg_catalog, public
    AS $$
    BEGIN
        DELETE FROM public.meterflow_tenant_contexts
        WHERE backend_pid = pg_backend_pid()
          AND transaction_id = pg_current_xact_id();
        RETURN;
    END
    $$;
    REVOKE ALL ON FUNCTION meterflow_current_tenant() FROM PUBLIC;
    REVOKE ALL ON FUNCTION clear_meterflow_tenant_context() FROM PUBLIC;
    """)
    op.execute("""
    ALTER TABLE tenants ENABLE ROW LEVEL SECURITY;
    ALTER TABLE subscriptions ENABLE ROW LEVEL SECURITY;
    ALTER TABLE tenant_api_keys ENABLE ROW LEVEL SECURITY;
    ALTER TABLE metering_requests ENABLE ROW LEVEL SECURITY;
    ALTER TABLE usage_events ENABLE ROW LEVEL SECURITY;
    CREATE POLICY tenant_tenant_isolation ON tenants
      USING (id = public.meterflow_current_tenant())
      WITH CHECK (id = public.meterflow_current_tenant());
    CREATE POLICY tenant_subscription_isolation ON subscriptions
      USING (tenant_id = public.meterflow_current_tenant())
      WITH CHECK (tenant_id = public.meterflow_current_tenant());
    CREATE POLICY tenant_api_key_isolation ON tenant_api_keys
      USING (tenant_id = public.meterflow_current_tenant())
      WITH CHECK (tenant_id = public.meterflow_current_tenant());
    CREATE POLICY tenant_metering_isolation ON metering_requests
      USING (tenant_id = public.meterflow_current_tenant())
      WITH CHECK (tenant_id = public.meterflow_current_tenant());
    CREATE POLICY tenant_usage_isolation ON usage_events
      USING (tenant_id = public.meterflow_current_tenant())
      WITH CHECK (tenant_id = public.meterflow_current_tenant());
    """)
    op.execute("""
    CREATE FUNCTION resolve_meterflow_api_key(p_key_hash CHAR(64))
    RETURNS TABLE(tenant_id UUID, tenant_status VARCHAR, key_active BOOLEAN)
    LANGUAGE plpgsql VOLATILE SECURITY DEFINER
    SET search_path = pg_catalog, public
    AS $$
    BEGIN
        SELECT k.tenant_id, t.status,
               (k.revoked_at IS NULL AND t.status = 'active')
        INTO tenant_id, tenant_status, key_active
        FROM public.tenant_api_keys AS k
        JOIN public.tenants AS t ON t.id = k.tenant_id
        WHERE k.key_hash = p_key_hash
        LIMIT 1;

        IF NOT FOUND THEN
            RETURN;
        END IF;

        IF key_active THEN
            DELETE FROM public.meterflow_tenant_contexts
            WHERE backend_pid = pg_backend_pid()
              AND transaction_id <> pg_current_xact_id();

            INSERT INTO public.meterflow_tenant_contexts
                (backend_pid, transaction_id, tenant_id)
            VALUES
                (pg_backend_pid(), pg_current_xact_id(), tenant_id)
            ON CONFLICT (backend_pid, transaction_id)
            DO UPDATE SET tenant_id = EXCLUDED.tenant_id;
        END IF;

        RETURN NEXT;
    END
    $$;
    REVOKE ALL ON FUNCTION resolve_meterflow_api_key(CHAR) FROM PUBLIC;
    """)
    op.execute("""
    DO $$
    BEGIN
        EXECUTE format('GRANT CONNECT ON DATABASE %I TO meterflow_app', current_database());
    END $$;
    GRANT USAGE ON SCHEMA public TO meterflow_app;
    GRANT SELECT ON plans, subscriptions, metering_requests, usage_events TO meterflow_app;
    GRANT INSERT ON metering_requests, usage_events TO meterflow_app;
    GRANT UPDATE (updated_at) ON subscriptions TO meterflow_app;
    GRANT UPDATE (status, response_status, response_body, completed_at)
        ON metering_requests TO meterflow_app;
    GRANT EXECUTE ON FUNCTION resolve_meterflow_api_key(CHAR) TO meterflow_app;
    GRANT EXECUTE ON FUNCTION meterflow_current_tenant() TO meterflow_app;
    GRANT EXECUTE ON FUNCTION clear_meterflow_tenant_context() TO meterflow_app;
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS usage_events CASCADE")
    op.execute("DROP TABLE IF EXISTS metering_requests CASCADE")
    op.execute("DROP TABLE IF EXISTS tenant_api_keys CASCADE")
    op.execute("DROP TABLE IF EXISTS subscriptions CASCADE")
    op.execute("DROP TABLE IF EXISTS plans CASCADE")
    op.execute("DROP TABLE IF EXISTS tenants CASCADE")
    op.execute("DROP TABLE IF EXISTS meterflow_tenant_contexts CASCADE")
    op.execute("DROP FUNCTION IF EXISTS resolve_meterflow_api_key(CHAR) CASCADE")
    op.execute("DROP FUNCTION IF EXISTS clear_meterflow_tenant_context() CASCADE")
    op.execute("DROP FUNCTION IF EXISTS meterflow_current_tenant() CASCADE")
