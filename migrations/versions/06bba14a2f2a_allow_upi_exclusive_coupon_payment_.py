"""Allow UPI exclusive coupon payment method

Revision ID: 06bba14a2f2a
Revises: f46dc5b1b5f0
Create Date: 2026-12-03 02:14:07.767402

"""

from alembic import op
import sqlalchemy as sa


# Revision identifiers, used by Alembic.
revision = '06bba14a2f2a'
down_revision = 'f46dc5b1b5f0'
branch_labels = None
depends_on = None


def upgrade():

    # Remove the existing payment method constraint
    op.drop_constraint(
        'ruchigo_coupon_payment_method_check',
        'ruchigo_coupon',
        type_='check'
    )

    # Create updated constraint with UPI support
    op.create_check_constraint(
        'ck_ruchigo_coupon_payment_method',
        'ruchigo_coupon',
        "payment_method IN ('cod', 'online', 'all', 'upi')"
    )


def downgrade():

    # Remove the new payment method constraint
    op.drop_constraint(
        'ck_ruchigo_coupon_payment_method',
        'ruchigo_coupon',
        type_='check'
    )

    # Restore the previous payment method constraint
    op.create_check_constraint(
        'ruchigo_coupon_payment_method_check',
        'ruchigo_coupon',
        "payment_method IN ('cod', 'online', 'all')"
    )