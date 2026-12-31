"""One thing the current turn of a chat has to answer: a trigger message, or a
due scheduled task (then ``trigger_tg_message_id`` is NULL).

A turn can hold several, in different topics, and more can join while it runs.
``agy`` posts into a topic with an open run, or says explicitly that it means
another one. ``sent_count`` counts what it did for the run (messages, reactions,
edits…). Rows are deleted when the turn ends;
``expires_at`` covers a worker that died first.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Index, Integer
from sqlalchemy.orm import Mapped, mapped_column

from src.domain.entities.base import Base, pk


class ReplyRun(Base):
    __tablename__ = "reply_runs"
    __table_args__ = (
        Index("ix_reply_runs_chat_id", "chat_id"),
        Index("ix_reply_runs_expires_at", "expires_at"),
    )

    id: Mapped[int] = pk()
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    thread_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("chat_threads.id", ondelete="CASCADE"), nullable=False
    )
    topic_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    trigger_tg_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sent_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # agy put its own reaction on the trigger, so the 👀 is already gone and must
    # not be "cleared" (a bot has one reaction per message).
    reacted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
