"""add restaurant partner order reminder

Revision ID: 9573362c6e24
Revises: together_request_20261218
Create Date: 2026-12-18 15:55:58.025365

"""

from alembic import op
import sqlalchemy as sa


# Revision identifiers
revision = '9573362c6e24'
down_revision = 'together_request_20261218'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'partner_order_reminder',

        sa.Column(
            'order_id',
            sa.Integer(),
            nullable=False
        ),

        sa.Column(
            'last_attempt_at',
            sa.DateTime(),
            nullable=False
        ),

        sa.ForeignKeyConstraint(
            ['order_id'],
            ['order.id'],
            ondelete='CASCADE'
        ),

        sa.PrimaryKeyConstraint('order_id')
    )


def downgrade():
    op.drop_table('partner_order_reminder')
    