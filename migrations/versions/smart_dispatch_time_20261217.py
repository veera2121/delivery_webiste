from alembic import op
import sqlalchemy as sa
revision = "smart_dispatch_time_20261217"
down_revision = "smart_dispatch_20261216"
branch_labels = None
depends_on = None

def upgrade():
    op.add_column("delivery_settings", sa.Column("smart_extra_time_min", sa.Float(), nullable=False, server_default=sa.text("15.0")))

def downgrade():
    op.drop_column("delivery_settings", "smart_extra_time_min")
