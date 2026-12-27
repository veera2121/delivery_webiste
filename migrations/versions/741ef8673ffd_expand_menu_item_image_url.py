"""Safely expand menu item image URL."""

from alembic import op
import sqlalchemy as sa

revision = '741ef8673ffd'
down_revision = 'menu_edit_url_20261219'
branch_labels = None
depends_on = None


def upgrade():
    columns = sa.inspect(op.get_bind()).get_columns("menu_items")
    column = next((c for c in columns if c["name"] == "image_url"), None)

    if column is None:
        raise RuntimeError("menu_items.image_url column missing")

    if isinstance(column["type"], sa.Text):
        return

    if not isinstance(column["type"], sa.String):
        raise RuntimeError("Unexpected image_url column type")

    op.alter_column(
        "menu_items",
        "image_url",
        existing_type=column["type"],
        type_=sa.Text(),
        existing_nullable=column["nullable"],
    )


def downgrade():
    raise RuntimeError(
        "Unsafe downgrade: preserve expanded image URLs."
    )
