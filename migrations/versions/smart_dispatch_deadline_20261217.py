from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
revision = 'smart_dispatch_deadline_20261217'
down_revision = 'smart_dispatch_seq_20261217'
branch_labels = None
depends_on = None

def upgrade():
    op.add_column('rider_route_sequence', sa.Column('pending', JSONB(), nullable=True))

def downgrade():
    op.drop_column('rider_route_sequence', 'pending')
