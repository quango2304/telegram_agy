"""one persistent agy session per chat

Revision ID: c3f5a9d21e74
Revises: a1c7e2b40f19
Create Date: 2026-12-31 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c3f5a9d21e74"
down_revision: str | Sequence[str] | None = "a1c7e2b40f19"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "chat_sessions",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("acp_session_id", sa.String(length=64), nullable=True),
        sa.Column("prompt_hash", sa.String(length=64), nullable=True),
        sa.Column("mcp_key", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("chat_id"),
        sa.UniqueConstraint("mcp_key"),
    )
    # Everything stored so far counts as handed over, or the first turn would
    # answer old triggers again. A new conversation still starts with the newest
    # messages as history. (Default true for the backfill, then false.)
    op.add_column(
        "messages",
        sa.Column("in_session", sa.Boolean(), server_default=sa.text("true"), nullable=False),
    )
    op.alter_column("messages", "in_session", server_default=sa.text("false"))
    op.create_index(
        "ix_messages_unseen",
        "messages",
        ["thread_id"],
        postgresql_where=sa.text("NOT in_session"),
    )
    op.drop_index("ix_messages_thread_trigger", table_name="messages")
    op.create_table(
        "reply_runs",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("thread_id", sa.BigInteger(), nullable=False),
        sa.Column("topic_id", sa.BigInteger(), nullable=False),
        sa.Column("trigger_tg_message_id", sa.BigInteger(), nullable=True),
        sa.Column("sent_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["thread_id"], ["chat_threads.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_reply_runs_chat_id", "reply_runs", ["chat_id"])
    op.create_index("ix_reply_runs_expires_at", "reply_runs", ["expires_at"])
    op.drop_table("agy_sessions")
    op.drop_column("chat_threads", "last_answered_message_id")
    op.add_column("chat_threads", sa.Column("topic_name", sa.String(length=256), nullable=True))


def downgrade() -> None:
    op.create_index(
        "ix_messages_thread_trigger", "messages", ["thread_id", "is_trigger", "id"]
    )
    op.drop_index("ix_messages_unseen", table_name="messages")
    op.drop_column("messages", "in_session")
    op.drop_column("chat_threads", "topic_name")
    op.add_column(
        "chat_threads", sa.Column("last_answered_message_id", sa.BigInteger(), nullable=True)
    )
    op.create_table(
        "agy_sessions",
        sa.Column("session_key", sa.String(length=64), nullable=False),
        sa.Column("thread_id", sa.BigInteger(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("trigger_tg_message_id", sa.BigInteger(), nullable=True),
        sa.Column("sent_count", sa.Integer(), server_default="0", nullable=False),
        sa.ForeignKeyConstraint(["thread_id"], ["chat_threads.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("session_key"),
    )
    op.create_index("ix_agy_sessions_expires_at", "agy_sessions", ["expires_at"])
    op.drop_table("reply_runs")
    op.drop_table("chat_sessions")
