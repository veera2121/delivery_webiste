from alembic import op
import sqlalchemy as sa
revision = 'together_20261217'
down_revision = 'smart_dispatch_deadline_20261217'
branch_labels = None
depends_on = None
def upgrade():
    op.create_table('together_invite', sa.Column('id',sa.Integer,primary_key=True),sa.Column('owner_id',sa.Integer,sa.ForeignKey('customer.id',ondelete='CASCADE'),nullable=False),sa.Column('joiner_id',sa.Integer,sa.ForeignKey('customer.id',ondelete='CASCADE')),sa.Column('label',sa.String(40),nullable=False),sa.Column('token_hash',sa.String(64),unique=True,nullable=False),sa.Column('state',sa.String(16),nullable=False),sa.Column('created_at',sa.DateTime(timezone=True),nullable=False),sa.Column('expires_at',sa.DateTime(timezone=True),nullable=False))
    op.create_index('ix_together_owner','together_invite',['owner_id'])
    op.create_index('ix_together_joiner','together_invite',['joiner_id'])
def downgrade():
    op.drop_table('together_invite')
