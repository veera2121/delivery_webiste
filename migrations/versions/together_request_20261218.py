from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
revision='together_request_20261218'
down_revision='together_cart_20261218'
branch_labels=None
depends_on=None

def upgrade():
    op.create_table('together_payment_request',
        sa.Column('id',sa.Integer,primary_key=True),
        sa.Column('connection_id',sa.Integer,sa.ForeignKey('together_invite.id'),nullable=False),
        sa.Column('sender_id',sa.Integer,sa.ForeignKey('customer.id'),nullable=False),
        sa.Column('recipient_id',sa.Integer,sa.ForeignKey('customer.id'),nullable=False),
        sa.Column('snapshot',JSONB,nullable=False),
        sa.Column('note',sa.String(200),nullable=False),
        sa.Column('created_at',sa.DateTime(timezone=True),nullable=False),
        sa.Column('expires_at',sa.DateTime(timezone=True),nullable=False),
        sa.Column('cancelled',sa.Boolean,server_default=sa.false(),nullable=False))

def downgrade():
    op.drop_table('together_payment_request')
