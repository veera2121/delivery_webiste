"""Add separate editable restaurant menu link.

Revision ID: menu_edit_url_20261219
Revises: e9d4cfd86ea4
"""
from alembic import op
import sqlalchemy as sa

revision = 'menu_edit_url_20261219'
down_revision = 'e9d4cfd86ea4'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("restaurant", sa.Column("sheet_edit_url", sa.String(length=1000), nullable=True))


def downgrade():
    op.drop_column("restaurant", "sheet_edit_url")
