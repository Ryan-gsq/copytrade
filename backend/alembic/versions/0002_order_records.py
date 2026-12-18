"""Add order_records table (B22 baseline).

Revision ID: 0002_order_records
Revises: 0001_initial
Create Date: 2026-12-19 00:00:00
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002_order_records"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if insp.has_table("order_records"):
        # Legacy DBs already carrying order_records from dynamic 0001_initial skip duplicate creation
        existing_idx = {idx["name"] for idx in insp.get_indexes("order_records")}
        if "ix_order_trader_time" not in existing_idx:
            op.create_index(
                "ix_order_trader_time",
                "order_records",
                ["trader_id", "order_update_time_ms"],
                unique=False,
            )
        return

    op.create_table(
        "order_records",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("trader_id", sa.String(length=64), nullable=False),
        sa.Column("source_id", sa.String(length=64), nullable=False),
        sa.Column("symbol", sa.String(length=64), nullable=False),
        sa.Column("base_asset", sa.String(length=32), nullable=True),
        sa.Column("quote_asset", sa.String(length=32), nullable=True),
        sa.Column("side", sa.String(length=16), nullable=False),
        sa.Column("position_side", sa.String(length=16), nullable=False),
        sa.Column("order_type", sa.String(length=24), nullable=False),
        sa.Column("executed_qty", sa.String(length=48), nullable=False),
        sa.Column("avg_price", sa.String(length=48), nullable=False),
        sa.Column("quote_value", sa.String(length=48), nullable=False),
        sa.Column("realized_pnl", sa.String(length=48), nullable=False),
        sa.Column("order_time_ms", sa.Integer(), nullable=False),
        sa.Column("order_update_time_ms", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["trader_id"], ["traders.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("trader_id", "source_id", name="uq_order_trader_source"),
    )
    op.create_index(
        "ix_order_trader_time",
        "order_records",
        ["trader_id", "order_update_time_ms"],
        unique=False,
    )


def downgrade() -> None:
    raise NotImplementedError("Production downgrades must restore from a consistent SQLite backup.")
