"""Reset migrated open-position loss risk states and drop write-only tables."""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007_audit_cleanup"
down_revision = "0006_open_position_loss_rule"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Also clear stale triggered states on databases that already ran the original 0006 migration
    op.execute(
        "DELETE FROM risk_states WHERE rule_id IN ("
        "SELECT id FROM risk_rules WHERE metric = 'open_position_loss_pct'"
        ") OR rule_id = 'rule:open_position_loss_pct'"
    )
    op.drop_table("copyist_snapshots")
    op.drop_table("observations")


def downgrade() -> None:
    op.create_table(
        "observations",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("trader_id", sa.String(length=64), nullable=False),
        sa.Column("stream", sa.String(length=32), nullable=False),
        sa.Column("source_id", sa.String(length=255), nullable=False),
        sa.Column("source_at_ms", sa.Integer(), nullable=False),
        sa.Column("collected_at_ms", sa.Integer(), nullable=False),
        sa.Column("historical", sa.Boolean(), nullable=False),
        sa.Column("quality", sa.String(length=24), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(["trader_id"], ["traders.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("trader_id", "stream", "source_id", name="uq_obs_dedup"),
    )
    op.create_index("ix_obs_trader_stream_time", "observations", ["trader_id", "stream", "source_at_ms"], unique=False)
    op.create_table(
        "copyist_snapshots",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("trader_id", sa.String(length=64), nullable=False),
        sa.Column("captured_at_ms", sa.Integer(), nullable=False),
        sa.Column("copy_portfolio_id", sa.String(length=64), nullable=False),
        sa.Column("nickname", sa.String(length=255), nullable=False),
        sa.Column("margin_balance", sa.String(length=48), nullable=False),
        sa.Column("total_pnl", sa.String(length=48), nullable=False),
        sa.Column("total_roi_pct", sa.String(length=48), nullable=False),
        sa.Column("entry_time_ms", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["trader_id"], ["traders.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("trader_id", "captured_at_ms", "copy_portfolio_id", name="uq_copier_snap"),
    )
    op.create_index("ix_copier_snap_trader_time", "copyist_snapshots", ["trader_id", "captured_at_ms"], unique=False)
