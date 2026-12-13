from alembic import op
import sqlalchemy as sa
revision = "finance_partial_20261213"
down_revision = "2938d476b7c1"
branch_labels = None
depends_on = None

def upgrade():
    constraints = sa.inspect(op.get_bind()).get_unique_constraints("settlement_payout")
    for c in constraints:
        if c["column_names"] == ["settlement_id"]:
            op.drop_constraint(c["name"], "settlement_payout", type_="unique")
    op.create_index("ix_settlement_payout_settlement_id", "settlement_payout", ["settlement_id"])

def downgrade():
    if op.get_bind().execute(sa.text("SELECT settlement_id FROM settlement_payout GROUP BY settlement_id HAVING count(*) > 1 LIMIT 1")).first():
        raise RuntimeError("Cannot downgrade with partial payment history")
    op.drop_index("ix_settlement_payout_settlement_id", table_name="settlement_payout")
    op.create_unique_constraint("settlement_payout_settlement_id_key", "settlement_payout", ["settlement_id"])
