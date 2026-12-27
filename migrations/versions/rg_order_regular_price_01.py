"""Add nullable regular customer price snapshot to order items.

No backfill: historical pre-offer prices remain unknown.
"""
from alembic import op
import sqlalchemy as sa

revision = 'rg_order_regular_price_01'
down_revision = '741ef8673ffd'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("order_item", sa.Column("regular_customer_unit_price", sa.Numeric(12, 2), nullable=True))


def downgrade():
    # Source rollback works with the additive column still present.
    # Never silently destroy saved historical pricing data.
    raise RuntimeError("Preserve regular customer price snapshots; roll back application code instead.")
