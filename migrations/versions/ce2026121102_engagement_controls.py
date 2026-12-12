"""Engagement scheduling and controls."""
from alembic import op
import sqlalchemy as sa
revision='ce2026121102'
down_revision='ce2026121101'
branch_labels=None
depends_on=None

def upgrade():
    op.create_table('engagement_settings',sa.Column('id',sa.Integer(),primary_key=True),*[sa.Column(n,sa.Boolean(),nullable=False,server_default=sa.true() if n=='paused' else sa.false()) for n in ('paused','meal','inactive','wallet')])
    op.add_column('engagement_message',sa.Column('scheduled_at',sa.DateTime()))
    op.add_column('engagement_message',sa.Column('sent_at',sa.DateTime()))
    op.add_column('engagement_message',sa.Column('platform',sa.String(10),nullable=False,server_default='both'))
    op.execute("UPDATE engagement_message SET sent_at=created_at WHERE state IN ('accepted','inbox_only','uncertain','sending')")

def downgrade():
    for n in ('platform','sent_at','scheduled_at'): op.drop_column('engagement_message',n)
    op.drop_table('engagement_settings')
