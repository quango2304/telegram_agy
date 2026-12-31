from __future__ import annotations

import secrets
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.domain.entities.chat_session import ChatSession
from src.domain.entities.reply_run import ReplyRun
from src.domain.interfaces.repositories import ISessionRepository


class SessionRepositoryImpl(ISessionRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_or_create(self, chat_id: int) -> ChatSession:
        query = select(ChatSession).where(ChatSession.chat_id == chat_id)
        found = (await self._session.execute(query)).scalar_one_or_none()
        if found is not None:
            return found  # no insert attempt: each one burns an id, and ids are uids
        await self._session.execute(
            pg_insert(ChatSession)
            .values(chat_id=chat_id, mcp_key=secrets.token_urlsafe(32))
            .on_conflict_do_nothing(index_elements=["chat_id"])
        )
        return (await self._session.execute(query)).scalar_one()

    async def get_by_key(self, mcp_key: str) -> ChatSession | None:
        return (
            await self._session.execute(select(ChatSession).where(ChatSession.mcp_key == mcp_key))
        ).scalar_one_or_none()

    async def save_conversation(
        self, chat_id: int, acp_session_id: str | None, prompt_hash: str | None
    ) -> None:
        await self._session.execute(
            update(ChatSession)
            .where(ChatSession.chat_id == chat_id)
            .values(acp_session_id=acp_session_id, prompt_hash=prompt_hash)
        )

    async def open_run(
        self,
        chat_id: int,
        thread_id: int,
        topic_id: int,
        trigger_tg_message_id: int | None,
        ttl_seconds: int,
    ) -> int:
        run = ReplyRun(
            chat_id=chat_id,
            thread_id=thread_id,
            topic_id=topic_id,
            trigger_tg_message_id=trigger_tg_message_id,
            sent_count=0,
            expires_at=datetime.now(UTC) + timedelta(seconds=ttl_seconds),
        )
        self._session.add(run)
        await self._session.flush()
        return run.id

    async def open_runs(self, chat_id: int) -> list[ReplyRun]:
        rows = await self._session.execute(
            select(ReplyRun)
            .where(ReplyRun.chat_id == chat_id, ReplyRun.expires_at > func.now())
            .order_by(ReplyRun.id)
        )
        return list(rows.scalars().all())

    async def runs_by_id(self, run_ids: Sequence[int]) -> list[ReplyRun]:
        rows = await self._session.execute(
            select(ReplyRun).where(ReplyRun.id.in_(run_ids)).order_by(ReplyRun.id)
        )
        return list(rows.scalars().all())

    async def bump_sent_count(self, run_id: int, by: int) -> None:
        await self._session.execute(
            update(ReplyRun)
            .where(ReplyRun.id == run_id)
            .values(sent_count=ReplyRun.sent_count + by)
        )

    async def mark_reacted(self, run_id: int) -> None:
        await self._session.execute(
            update(ReplyRun).where(ReplyRun.id == run_id).values(reacted=True)
        )

    async def close_runs(self, run_ids: Sequence[int]) -> None:
        await self._session.execute(delete(ReplyRun).where(ReplyRun.id.in_(run_ids)))

    async def purge_expired(self) -> int:
        result = await self._session.execute(
            delete(ReplyRun).where(ReplyRun.expires_at < func.now())
        )
        return int(getattr(result, "rowcount", 0) or 0)
