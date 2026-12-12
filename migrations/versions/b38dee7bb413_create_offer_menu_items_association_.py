
"""Create offer menu items association table

Revision ID: b38dee7bb413
Revises: 381fd6b8e41f
Create Date: 2026-11-17 16:21:20.303904
"""

from alembic import op
import sqlalchemy as sa

# revision identifiers
revision = 'b38dee7bb413'
down_revision = '381fd6b8e41f'
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    # Create only if the table does not exist
    if not inspector.has_table('offer_menu_items'):
        op.create_table(
            'offer_menu_items',
            sa.Column(
                'offer_id',
                sa.Integer(),
                nullable=False
            ),
            sa.Column(
                'menu_item_id',
                sa.Integer(),
                nullable=False
            ),
            sa.ForeignKeyConstraint(
                ['offer_id'],
                ['restaurant_offer.id'],
                ondelete='CASCADE'
            ),
            sa.ForeignKeyConstraint(
                ['menu_item_id'],
                ['menu_items.id'],
                ondelete='CASCADE'
            ),
            sa.PrimaryKeyConstraint(
                'offer_id',
                'menu_item_id'
            )
        )


def downgrade():
    op.drop_table('offer_menu_items')
