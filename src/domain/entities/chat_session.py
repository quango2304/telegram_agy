"""The one persistent ``agy`` conversation of a chat.

One row per ``chat_id``: a private chat, or a whole group with every forum topic
in it. The conversation itself lives in ``agy``'s own files under the chat's
home directory (``infrastructure/agy/session_pool.py``); this row is how to find
it again. What it has been told is on the messages (``Message.in_session``).
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, String
from sqlalchemy.orm import Mapped, mapped_column

from src.domain.entities.base import Base, created_at_col, pk, updated_at_col


class ChatSession(Base):
    __tablename__ = "chat_sessions"

    # Also decides the chat's Linux uid in the agent container.
    id: Mapped[int] = pk()
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False, unique=True)
    # agy's conversation id. NULL until the first turn, or after it was lost.
    acp_session_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Hash of the standing instructions the conversation already carries. agy
    # *appends* on every resume, so they are re-sent only when this changes.
    prompt_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Sent by agy as an HTTP header on every MCP call; the model never sees it.
    mcp_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    created_at: Mapped[datetime] = created_at_col()
    updated_at: Mapped[datetime] = updated_at_col()
