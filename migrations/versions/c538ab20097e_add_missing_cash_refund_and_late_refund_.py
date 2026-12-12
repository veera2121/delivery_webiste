"""Add missing cash refund and late refund intent tables

Revision ID: c538ab20097e
Revises: 581bed5883e1
Create Date: 2026-12-12 17:46:29.571652

"""

from alembic import op
import sqlalchemy as sa


revision = 'c538ab20097e'
down_revision = '581bed5883e1'
branch_labels = None
depends_on = None


def upgrade():

    # COD CASH REFUND CONFIRMATION

    op.create_table(
        'wallet_cash_refund_confirmation',

        sa.Column('id', sa.Integer(), nullable=False),

        sa.Column('order_id', sa.Integer(), nullable=False),

        sa.Column('reference', sa.String(120), nullable=False),

        sa.Column('amount_paise', sa.Integer(), nullable=False),

        sa.Column('actor', sa.String(120), nullable=False),

        sa.Column('reason', sa.String(250), nullable=False),

        sa.Column('created_at', sa.DateTime(), nullable=False),

        sa.PrimaryKeyConstraint('id'),

        sa.ForeignKeyConstraint(
            ['order_id'],
            ['order.id']
        ),

        sa.UniqueConstraint('reference'),

        sa.CheckConstraint('amount_paise > 0')
    )

    op.create_index(
        'ix_wallet_cash_refund_confirmation_order_id',
        'wallet_cash_refund_confirmation',
        ['order_id'],
        unique=False
    )

    # LATE PAYMENT REFUND INTENT

    op.create_table(
        'ruchigo_late_refund_intent',

        sa.Column(
            'payment_id',
            sa.String(80),
            nullable=False
        ),

        sa.Column(
            'order_pk',
            sa.Integer(),
            nullable=False
        ),

        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            server_default=sa.text('now()'),
            nullable=False
        ),

        sa.PrimaryKeyConstraint('payment_id')
    )


def downgrade():

    raise RuntimeError(
        "Financial audit tables must not be automatically dropped."
    )