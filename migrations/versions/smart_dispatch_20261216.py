from alembic import op
import sqlalchemy as sa
revision = "smart_dispatch_20261216"
down_revision = "6e0d11870888"
branch_labels = None
depends_on = None

def upgrade():
    op.add_column("delivery_settings", sa.Column("smart_batch_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")))
    op.add_column("delivery_settings", sa.Column("smart_multi_restaurant", sa.Boolean(), nullable=False, server_default=sa.text("true")))
    op.add_column("delivery_settings", sa.Column("smart_same_customer", sa.Boolean(), nullable=False, server_default=sa.text("true")))
    op.add_column("delivery_settings", sa.Column("smart_after_pickup", sa.Boolean(), nullable=False, server_default=sa.text("true")))
    op.add_column("delivery_settings", sa.Column("smart_restaurant_km", sa.Float(), nullable=False, server_default=sa.text("1.0")))
    op.add_column("delivery_settings", sa.Column("smart_route_km", sa.Float(), nullable=False, server_default=sa.text("1.0")))
    op.add_column("delivery_settings", sa.Column("smart_detour_km", sa.Float(), nullable=False, server_default=sa.text("1.5")))
    op.add_column("delivery_settings", sa.Column("smart_delay_min", sa.Float(), nullable=False, server_default=sa.text("5.0")))
    op.add_column("delivery_settings", sa.Column("smart_stop_min", sa.Float(), nullable=False, server_default=sa.text("2.0")))

def downgrade():
    op.drop_column("delivery_settings", "smart_stop_min")
    op.drop_column("delivery_settings", "smart_delay_min")
    op.drop_column("delivery_settings", "smart_detour_km")
    op.drop_column("delivery_settings", "smart_route_km")
    op.drop_column("delivery_settings", "smart_restaurant_km")
    op.drop_column("delivery_settings", "smart_after_pickup")
    op.drop_column("delivery_settings", "smart_same_customer")
    op.drop_column("delivery_settings", "smart_multi_restaurant")
    op.drop_column("delivery_settings", "smart_batch_enabled")
