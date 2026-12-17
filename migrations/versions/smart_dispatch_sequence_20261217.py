from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
revision = 'smart_dispatch_seq_20261217'
down_revision = 'smart_dispatch_time_20261217'
branch_labels = None
depends_on = None

def upgrade():
    op.create_table('rider_route_sequence', sa.Column('rider_id', sa.Integer(), sa.ForeignKey('delivery_person.id', ondelete='CASCADE'), primary_key=True), sa.Column('stops', JSONB(), nullable=False))

def downgrade():
    op.drop_table('rider_route_sequence')
