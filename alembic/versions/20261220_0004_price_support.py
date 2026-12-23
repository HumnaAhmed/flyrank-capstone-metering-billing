"""Record whether a subscription is on the supported (configured Pro) price.

Kept separate from `status`, which always mirrors Stripe. Existing rows are
supported. meterflow_app can read the column but not change it.
"""

from alembic import op


revision = "20261220_0004"
down_revision = "20261220_0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    ALTER TABLE subscriptions ADD COLUMN price_supported BOOLEAN NOT NULL DEFAULT TRUE;
    GRANT UPDATE (price_supported) ON subscriptions TO meterflow_billing;
    """)


def downgrade() -> None:
    raise NotImplementedError(
        "Forward-only: dropping price_supported would restore access to blocked subscriptions."
    )
