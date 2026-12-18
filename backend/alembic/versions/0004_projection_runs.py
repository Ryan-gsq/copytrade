"""Add versioned projection tables (projection_runs, projection_heads, transfer_context).

Revision ID: 0004_projection_runs
Revises: 0003_sync_state
Create Date: 2026-12-19 01:31:00
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004_projection_runs"
down_revision = "0003_sync_state"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "projection_runs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("trader_id", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=48), nullable=False),
        sa.Column("algorithm_version", sa.Integer(), nullable=False),
        sa.Column("input_revision", sa.Integer(), nullable=False),
        sa.Column("parameters_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("covered_from_ms", sa.Integer(), nullable=True),
        sa.Column("covered_to_ms", sa.Integer(), nullable=True),
        sa.Column("started_at_ms", sa.Integer(), nullable=False),
        sa.Column("finished_at_ms", sa.Integer(), nullable=True),
        sa.Column("result_count", sa.Integer(), nullable=False),
        sa.Column("quality_json", sa.Text(), nullable=False),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.ForeignKeyConstraint(["trader_id"], ["traders.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_proj_runs_trader_name", "projection_runs", ["trader_id", "name", "id"], unique=False)

    op.create_table(
        "projection_heads",
        sa.Column("trader_id", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=48), nullable=False),
        sa.Column("input_revision", sa.Integer(), nullable=False),
        sa.Column("dirty_from_ms", sa.Integer(), nullable=True),
        sa.Column("active_run_id", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(["active_run_id"], ["projection_runs.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["trader_id"], ["traders.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("trader_id", "name"),
    )

    op.create_table(
        "transfer_context",
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.Column("transfer_id", sa.Integer(), nullable=False),
        sa.Column("equity_before", sa.String(length=48), nullable=True),
        sa.Column("equity_ratio_pct", sa.String(length=32), nullable=True),
        sa.Column("floating_pnl_at_time", sa.String(length=48), nullable=True),
        sa.Column("in_position_flag", sa.Boolean(), nullable=False),
        sa.Column("context_tags_json", sa.Text(), nullable=False),
        sa.Column("quality", sa.String(length=24), nullable=False),
        sa.Column("evidence_json", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["projection_runs.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["transfer_id"], ["transfer_records.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("run_id", "transfer_id"),
    )


def downgrade() -> None:
    raise NotImplementedError("Production downgrades must restore from a consistent SQLite backup.")
