from __future__ import annotations

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.domain.entities.chat_thread import ChatThread
from src.domain.interfaces.repositories import IThreadRepository


class ThreadRepositoryImpl(IThreadRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_or_create(
        self,
        chat_id: int,
        topic_id: int,
        chat_type: str,
        title: str | None,
        topic_name: str | None = None,
    ) -> ChatThread:
        # One statement — two pollers/workers can race on the same new thread.
        # topic_name comes from the topic's root message, which keeps the name
        # it was created with, so it never overwrites a later rename.
        stmt = (
            pg_insert(ChatThread)
            .values(
                chat_id=chat_id,
                topic_id=topic_id,
                chat_type=chat_type,
                title=title,
                topic_name=topic_name,
            )
            .on_conflict_do_update(
                index_elements=["chat_id", "topic_id"],
                set_={
                    "title": title,
                    "chat_type": chat_type,
                    "topic_name": func.coalesce(ChatThread.topic_name, topic_name),
                    "updated_at": func.now(),
                },
            )
            .returning(ChatThread)
        )
        return (await self._session.execute(stmt)).scalar_one()

    async def get_by_id(self, thread_id: int) -> ChatThread | None:
        return await self._session.get(ChatThread, thread_id)

    async def list_for_chat(self, chat_id: int) -> list[ChatThread]:
        rows = await self._session.execute(
            select(ChatThread).where(ChatThread.chat_id == chat_id).order_by(ChatThread.topic_id)
        )
        return list(rows.scalars().all())

    async def rename_topic(self, chat_id: int, topic_id: int, name: str) -> None:
        await self._session.execute(
            update(ChatThread)
            .where(ChatThread.chat_id == chat_id, ChatThread.topic_id == topic_id)
            .values(topic_name=name)
        )
