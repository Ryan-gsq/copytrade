"""Preserve entry exposure and cache public maintenance schedules."""
import sqlalchemy as sa
from alembic import op

revision = "0005_position_risk"
down_revision = "0004_projection_runs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("active_positions", sa.Column("entry_notional_pct", sa.String(48), nullable=True))
    op.create_table(
        "maintenance_schedules",
        sa.Column("symbol", sa.String(64), primary_key=True),
        sa.Column("tiers_json", sa.Text(), nullable=False),
        sa.Column("fetched_at_ms", sa.Integer(), nullable=False),
    )
    op.execute("UPDATE traders SET estimated_balance = margin_balance")


def downgrade() -> None:
    op.drop_table("maintenance_schedules")
    op.drop_column("active_positions", "entry_notional_pct")
