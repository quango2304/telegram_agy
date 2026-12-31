"""remember that the bot reacted to a trigger itself

Revision ID: e7b41c0d9a35
Revises: c3f5a9d21e74
Create Date: 2026-12-31 14:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e7b41c0d9a35"
down_revision: str | Sequence[str] | None = "c3f5a9d21e74"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "reply_runs",
        sa.Column("reacted", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("reply_runs", "reacted")
