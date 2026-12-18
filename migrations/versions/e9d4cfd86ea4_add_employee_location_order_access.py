"""Add employee location order access

Revision ID: e9d4cfd86ea4
Revises: 9573362c6e24
Create Date: 2026-12-18 17:38:01.509944

"""

from alembic import op
import sqlalchemy as sa


revision = 'e9d4cfd86ea4'
down_revision = '9573362c6e24'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        'employee_location_assignment',
        sa.Column(
            'order_access',
            sa.String(length=10),
            server_default=sa.text("'both'"),
            nullable=False
        )
    )


def downgrade():
    op.drop_column(
        'employee_location_assignment',
        'order_access'
    )