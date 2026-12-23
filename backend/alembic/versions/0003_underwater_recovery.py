"""Track continuous profitable streak on open positions to debounce underwater hold resets."""

import sqlalchemy as sa

from alembic import op

revision = "0003_underwater_recovery"
down_revision = "0002_equity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("positions", sa.Column("profitable_since_ms", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("positions", "profitable_since_ms")
