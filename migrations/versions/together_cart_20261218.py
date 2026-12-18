from alembic import op
import sqlalchemy as sa
revision = 'together_cart_20261218'
down_revision = 'together_20261217'
branch_labels = None
depends_on = None

def upgrade():
    op.create_table('together_cart_item',
        sa.Column('connection_id',sa.Integer,sa.ForeignKey('together_invite.id',ondelete='CASCADE'),primary_key=True),
        sa.Column('customer_id',sa.Integer,sa.ForeignKey('customer.id',ondelete='CASCADE'),primary_key=True),
        sa.Column('item_id',sa.Integer,sa.ForeignKey('menu_items.id',ondelete='CASCADE'),primary_key=True),
        sa.Column('quantity',sa.Integer,nullable=False),
        sa.CheckConstraint('quantity BETWEEN 1 AND 20',name='ck_together_cart_qty'))

def downgrade():
    op.drop_table('together_cart_item')
