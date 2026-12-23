"""Persist the wallet baseline, calibration bounds, settlement adjustments and independent poll intervals."""

import sqlalchemy as sa

from alembic import op

revision = "0002_equity"
down_revision = "0001_initial"
branch_labels = None
depends_on = None

trader_columns = (
    sa.Column("wallet_anchor", sa.String(48)),
    sa.Column("wallet_anchor_at_ms", sa.Integer()),
    sa.Column("wallet_lower", sa.String(48)),
    sa.Column("wallet_upper", sa.String(48)),
    sa.Column("wallet_balance", sa.String(48)),
    sa.Column("margin_balance_changed_at_ms", sa.Integer()),
    sa.Column("equity_discrepancy", sa.String(48)),
    sa.Column("equity_suspect", sa.Boolean(), nullable=False, server_default="0"),
    sa.Column("transfer_interval_seconds", sa.Integer(), nullable=False, server_default="30"),
    sa.Column("history_interval_seconds", sa.Integer(), nullable=False, server_default="60"),
    sa.Column("equity_interval_seconds", sa.Integer(), nullable=False, server_default="300"),
)


def upgrade() -> None:
    for column in trader_columns:
        op.add_column("traders", column)

    op.create_table(
        "wallet_settlements",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("trader_id", sa.String(64), sa.ForeignKey("traders.id", ondelete="CASCADE"), nullable=False),
        sa.Column("lifecycle_id", sa.String(128), nullable=False),
        sa.Column("report_id", sa.String(128), nullable=False),
        sa.Column("observed_at_ms", sa.Integer(), nullable=False),
        sa.Column("effective_at_ms", sa.Integer(), nullable=False),
        sa.Column("closed_volume", sa.String(48), nullable=False),
        sa.Column("gross_pnl", sa.String(48), nullable=False),
        sa.Column("net_pnl", sa.String(48), nullable=False),
        sa.Column("revision_key", sa.String(64), nullable=False),
        sa.UniqueConstraint("trader_id", "lifecycle_id", "revision_key", name="uq_wallet_settlement_rev"),
    )
    op.create_index(
        "ix_wallet_settlement_life",
        "wallet_settlements",
        ["trader_id", "lifecycle_id", "effective_at_ms", "id"],
    )


def downgrade() -> None:
    op.drop_index("ix_wallet_settlement_life", table_name="wallet_settlements")
    op.drop_table("wallet_settlements")
    for column in reversed(trader_columns):
        op.drop_column("traders", column.name)
