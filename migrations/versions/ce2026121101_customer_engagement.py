"""Customer engagement foundation."""
from alembic import op
import sqlalchemy as sa
revision='ce2026121101'
down_revision='52d868462c71'
branch_labels=None
depends_on=None

def upgrade():
    op.create_table('engagement_preference',sa.Column('customer_id',sa.Integer(),sa.ForeignKey('customer.id'),primary_key=True),sa.Column('opted_in',sa.Boolean(),nullable=False),sa.Column('last_active',sa.DateTime(),nullable=False))
    op.create_table('engagement_device',sa.Column('token',sa.String(512),primary_key=True),sa.Column('customer_id',sa.Integer(),sa.ForeignKey('customer.id'),nullable=False),sa.Column('platform',sa.String(10),nullable=False),sa.Column('updated_at',sa.DateTime(),nullable=False))
    op.create_index('ix_engagement_device_customer_id','engagement_device',['customer_id'])
    op.create_table('engagement_message',sa.Column('id',sa.Integer(),primary_key=True),sa.Column('customer_id',sa.Integer(),sa.ForeignKey('customer.id'),nullable=False),sa.Column('key',sa.String(100),nullable=False),sa.Column('title',sa.String(120),nullable=False),sa.Column('body',sa.String(500),nullable=False),sa.Column('state',sa.String(20),nullable=False),sa.Column('created_at',sa.DateTime(),nullable=False),sa.Column('read_at',sa.DateTime()),sa.UniqueConstraint('customer_id','key',name='uq_engagement_customer_key'))
    op.create_index('ix_engagement_message_customer_id','engagement_message',['customer_id'])

def downgrade():
    for table in ('engagement_message','engagement_device','engagement_preference'): op.drop_table(table)
