"""Add food image library safely.

Revision ID: 2938d476b7c1
Revises: c538ab20097e
Create Date: 2026-12-13 13:10:20.815693
"""

from alembic import op
import sqlalchemy as sa


# Revision identifiers
revision = "2938d476b7c1"
down_revision = "c538ab20097e"
branch_labels = None
depends_on = None


def upgrade():

    # ========================================================
    # FOOD LIBRARY CHANGE HISTORY
    # ========================================================

    op.create_table(
        "food_library_changes",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("item_id", sa.Integer(), nullable=False),
        sa.Column("old_url", sa.Text(), nullable=True),
        sa.Column("new_url", sa.Text(), nullable=False),
        sa.Column("undone", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("id")
    )

    op.create_index(
        "ix_food_library_changes_item_id",
        "food_library_changes",
        ["item_id"],
        unique=False
    )

    # ========================================================
    # FOOD IMAGE LIBRARY
    # ========================================================

    op.create_table(
        "food_library_images",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("category", sa.String(length=120), nullable=False),
        sa.Column("kind", sa.String(length=40), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("aliases", sa.Text(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("id")
    )


def downgrade():

    # Remove only tables created by this migration.

    op.drop_table("food_library_images")

    op.drop_index(
        "ix_food_library_changes_item_id",
        table_name="food_library_changes"
    )

    op.drop_table("food_library_changes")