from alembic import op
import sqlalchemy as sa
revision = 'ce2026121103'
down_revision = 'ce2026121102'
branch_labels = depends_on = None

def upgrade():
    for name, typ in [('latitude',sa.Float()),('longitude',sa.Float()),('city',sa.String(100)),('context_at',sa.DateTime()),('cart_restaurant_id',sa.Integer()),('cart_hash',sa.String(64)),('cart_changed_at',sa.DateTime())]:
        op.add_column('engagement_preference',sa.Column(name,typ))
    for name,typ in [('opened_at',sa.DateTime()),('target_restaurant_id',sa.Integer())]:
        op.add_column('engagement_message',sa.Column(name,typ))
    for name in ('abandoned','nearby','offers'):
        op.add_column('engagement_settings',sa.Column(name,sa.Boolean(),nullable=False,server_default=sa.false()))

def downgrade():
    for table,names in [('engagement_settings',('abandoned','nearby','offers')),('engagement_message',('opened_at','target_restaurant_id')),('engagement_preference',('latitude','longitude','city','context_at','cart_restaurant_id','cart_hash','cart_changed_at'))]:
        for name in names: op.drop_column(table,name)
