"""Add sync_state table for persistent collector progress and cursors.

Revision ID: 0003_sync_state
Revises: 0002_order_records
Create Date: 2026-12-19 01:30:00
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003_sync_state"
down_revision = "0002_order_records"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "sync_state",
        sa.Column("trader_id", sa.String(length=64), nullable=False),
        sa.Column("stream", sa.String(length=48), nullable=False),
        sa.Column("lane", sa.String(length=24), nullable=False),
        sa.Column("cursor_json", sa.Text(), nullable=True),
        sa.Column("covered_from_ms", sa.Integer(), nullable=True),
        sa.Column("covered_to_ms", sa.Integer(), nullable=True),
        sa.Column("coverage", sa.String(length=24), nullable=False),
        sa.Column("last_attempt_ms", sa.Integer(), nullable=True),
        sa.Column("last_success_ms", sa.Integer(), nullable=True),
        sa.Column("next_due_ms", sa.Integer(), nullable=True),
        sa.Column("failure_count", sa.Integer(), nullable=False),
        sa.Column("empty_streak", sa.Integer(), nullable=False),
        sa.Column("last_error_code", sa.String(length=64), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["trader_id"], ["traders.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("trader_id", "stream", "lane"),
    )
    op.create_index("ix_sync_state_due", "sync_state", ["lane", "next_due_ms"], unique=False)


def downgrade() -> None:
    raise NotImplementedError("Production downgrades must restore from a consistent SQLite backup.")
