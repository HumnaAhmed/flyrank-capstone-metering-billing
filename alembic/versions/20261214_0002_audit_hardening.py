"""Harden tenant context and represent unknown event costs.

This migration is intentionally forward-only. Downgrade is unsupported because
rolling back would either drop `meterflow_tenant_contexts` and revert RLS to
less-restrictive policies, or re-impose `NOT NULL` on `usage_events.cost_microusd`
after unknown (`NULL`) costs have been recorded. Any future schema correction
must be applied via a new forward migration.
"""

from alembic import op


revision = "20261214_0002"
down_revision = "20261214_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    ALTER ROLE meterflow_app LOGIN NOSUPERUSER NOCREATEDB
        NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD NULL;
    """)
    op.execute("""
    CREATE TABLE IF NOT EXISTS meterflow_tenant_contexts (
        backend_pid INTEGER NOT NULL,
        transaction_id XID8 NOT NULL,
        tenant_id UUID NOT NULL REFERENCES tenants(id),
        PRIMARY KEY (backend_pid, transaction_id)
    );
    REVOKE ALL ON meterflow_tenant_contexts FROM PUBLIC, meterflow_app;
    ALTER TABLE usage_events ALTER COLUMN cost_microusd DROP NOT NULL;
    DROP POLICY IF EXISTS tenant_tenant_isolation ON tenants;
    DROP POLICY IF EXISTS tenant_subscription_isolation ON subscriptions;
    DROP POLICY IF EXISTS tenant_api_key_isolation ON tenant_api_keys;
    DROP POLICY IF EXISTS tenant_metering_isolation ON metering_requests;
    DROP POLICY IF EXISTS tenant_usage_isolation ON usage_events;
    """)
    op.execute("DROP FUNCTION IF EXISTS resolve_meterflow_api_key(CHAR)")
    op.execute("""
    CREATE OR REPLACE FUNCTION meterflow_current_tenant()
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
    CREATE OR REPLACE FUNCTION clear_meterflow_tenant_context()
    RETURNS VOID
    LANGUAGE plpgsql VOLATILE SECURITY DEFINER
    SET search_path = pg_catalog, public
    AS $body$
    BEGIN
        DELETE FROM public.meterflow_tenant_contexts
        WHERE backend_pid = pg_backend_pid()
          AND transaction_id = pg_current_xact_id();
        RETURN;
    END
    $body$;
    REVOKE ALL ON FUNCTION meterflow_current_tenant() FROM PUBLIC;
    REVOKE ALL ON FUNCTION clear_meterflow_tenant_context() FROM PUBLIC;
    """)
    op.execute("""
    CREATE FUNCTION resolve_meterflow_api_key(p_key_hash CHAR(64))
    RETURNS TABLE(tenant_id UUID, tenant_status VARCHAR, key_active BOOLEAN)
    LANGUAGE plpgsql VOLATILE SECURITY DEFINER
    SET search_path = pg_catalog, public
    AS $body$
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
    $body$;
    REVOKE ALL ON FUNCTION resolve_meterflow_api_key(CHAR) FROM PUBLIC;
    """)
    op.execute("""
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
    REVOKE ALL ON tenants, tenant_api_keys, subscriptions, metering_requests,
        usage_events FROM meterflow_app;
    GRANT SELECT ON plans, subscriptions, metering_requests, usage_events
        TO meterflow_app;
    GRANT INSERT ON metering_requests, usage_events TO meterflow_app;
    GRANT UPDATE (updated_at) ON subscriptions TO meterflow_app;
    GRANT UPDATE (status, response_status, response_body, completed_at)
        ON metering_requests TO meterflow_app;
    GRANT EXECUTE ON FUNCTION resolve_meterflow_api_key(CHAR) TO meterflow_app;
    GRANT EXECUTE ON FUNCTION meterflow_current_tenant() TO meterflow_app;
    GRANT EXECUTE ON FUNCTION clear_meterflow_tenant_context() TO meterflow_app;
    """)


def downgrade() -> None:
    # Intentionally unsupported: this hardening migration is forward-only.
    raise NotImplementedError(
        "Audit hardening is forward-only and requires an explicit data-preserving rollback plan."
    )
