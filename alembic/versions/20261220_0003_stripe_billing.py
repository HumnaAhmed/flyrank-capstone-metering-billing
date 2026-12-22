"""Stripe billing tables and the dedicated meterflow_billing role.

Forward-only, like 20261214_0002: dropping these tables would discard webhook
deduplication history and the Checkout-to-tenant bindings.

Existing tables, policies and meterflow_app grants are not changed.
"""

from alembic import op


revision = "20261220_0003"
down_revision = "20261214_0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    DO $$ BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meterflow_billing') THEN
            CREATE ROLE meterflow_billing LOGIN;
        END IF;
    END $$;
    """)
    op.execute("""
    ALTER ROLE meterflow_billing LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
        NOINHERIT NOREPLICATION NOBYPASSRLS PASSWORD NULL;
    """)
    op.execute("""
    CREATE TABLE stripe_checkout_sessions (
        id UUID PRIMARY KEY,
        tenant_id UUID NOT NULL REFERENCES tenants(id),
        stripe_session_id VARCHAR(255) UNIQUE,
        price_id VARCHAR(255) NOT NULL,
        status VARCHAR(16) NOT NULL
            CHECK (status IN ('creating', 'open', 'completed', 'expired', 'failed')),
        stripe_customer_id VARCHAR(255),
        stripe_subscription_id VARCHAR(255) UNIQUE,
        created_at TIMESTAMPTZ NOT NULL,
        expires_at TIMESTAMPTZ NOT NULL,
        completed_at TIMESTAMPTZ
    );
    CREATE UNIQUE INDEX stripe_checkout_one_pending_per_tenant
        ON stripe_checkout_sessions(tenant_id) WHERE status IN ('creating', 'open');

    CREATE TABLE stripe_webhook_events (
        id UUID PRIMARY KEY,
        stripe_event_id VARCHAR(255) NOT NULL UNIQUE,
        event_type VARCHAR(120) NOT NULL,
        stripe_object_id VARCHAR(255),
        stripe_subscription_id VARCHAR(255),
        event_created TIMESTAMPTZ NOT NULL,
        payload JSONB NOT NULL,
        status VARCHAR(16) NOT NULL
            CHECK (status IN ('received', 'applied', 'ignored', 'deferred')),
        reason VARCHAR(40),
        received_at TIMESTAMPTZ NOT NULL,
        processed_at TIMESTAMPTZ
    );
    CREATE INDEX stripe_webhook_events_subscription
        ON stripe_webhook_events(stripe_subscription_id, status, event_created);
    """)
    op.execute("""
    ALTER TABLE stripe_checkout_sessions ENABLE ROW LEVEL SECURITY;
    ALTER TABLE stripe_webhook_events ENABLE ROW LEVEL SECURITY;
    CREATE POLICY billing_checkout_access ON stripe_checkout_sessions
        TO meterflow_billing USING (true) WITH CHECK (true);
    CREATE POLICY billing_event_access ON stripe_webhook_events
        TO meterflow_billing USING (true) WITH CHECK (true);
    CREATE POLICY billing_subscription_read ON subscriptions
        FOR SELECT TO meterflow_billing USING (true);
    CREATE POLICY billing_subscription_insert ON subscriptions
        FOR INSERT TO meterflow_billing WITH CHECK (true);
    CREATE POLICY billing_subscription_update ON subscriptions
        FOR UPDATE TO meterflow_billing USING (true) WITH CHECK (true);
    """)
    op.execute("""
    DO $$
    BEGIN
        EXECUTE format('GRANT CONNECT ON DATABASE %I TO meterflow_billing', current_database());
    END $$;
    REVOKE ALL ON stripe_checkout_sessions, stripe_webhook_events FROM PUBLIC, meterflow_app;
    GRANT USAGE ON SCHEMA public TO meterflow_billing;
    GRANT SELECT ON plans TO meterflow_billing;
    GRANT SELECT, INSERT ON subscriptions, stripe_checkout_sessions, stripe_webhook_events
        TO meterflow_billing;
    GRANT UPDATE (plan_id, status, stripe_customer_id, stripe_subscription_id,
        current_period_start, current_period_end, ended_at, updated_at)
        ON subscriptions TO meterflow_billing;
    GRANT UPDATE (status, stripe_session_id, stripe_customer_id, stripe_subscription_id,
        expires_at, completed_at) ON stripe_checkout_sessions TO meterflow_billing;
    GRANT UPDATE (status, reason, processed_at) ON stripe_webhook_events TO meterflow_billing;
    -- The existing PUBLIC-wide subscription policy calls this function, so any
    -- role that queries the table must be able to execute it. For the billing
    -- role it always returns NULL: it has no way to establish a tenant context.
    GRANT EXECUTE ON FUNCTION meterflow_current_tenant() TO meterflow_billing;
    """)


def downgrade() -> None:
    raise NotImplementedError(
        "Stripe billing migration is forward-only and requires an explicit data-preserving rollback plan."
    )
