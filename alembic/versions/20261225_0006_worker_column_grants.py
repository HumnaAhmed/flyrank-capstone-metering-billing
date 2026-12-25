"""Limit meterflow_worker to the usage_events columns the monthly rollup reads.

Revision 0005 granted SELECT on the whole table. Only privileges of
meterflow_worker change: no data, policy or other role is touched.
Forward-only: downgrading would widen the worker's access again.
"""

from alembic import op


revision = "20261225_0006"
down_revision = "20261225_0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    REVOKE SELECT ON usage_events FROM meterflow_worker;
    GRANT SELECT (tenant_id, occurred_at, usage_type, quantity, input_tokens,
        cached_input_tokens, output_tokens, reasoning_tokens, cost_microusd)
        ON usage_events TO meterflow_worker;
    """)


def downgrade() -> None:
    raise NotImplementedError(
        "Forward-only: downgrading would widen meterflow_worker's access to usage_events."
    )
