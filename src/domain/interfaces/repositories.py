"""Repository Protocols (KB rules §3: ``I`` prefix, no ``Protocol`` suffix)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Protocol

from src.domain.entities.chat_memory import ChatMemory
from src.domain.entities.chat_session import ChatSession
from src.domain.entities.chat_thread import ChatThread
from src.domain.entities.message import Message
from src.domain.entities.reply_run import ReplyRun
from src.domain.entities.scheduled_task import ScheduledTask


class IThreadRepository(Protocol):
    async def get_or_create(
        self,
        chat_id: int,
        topic_id: int,
        chat_type: str,
        title: str | None,
        topic_name: str | None = None,
    ) -> ChatThread: ...

    async def get_by_id(self, thread_id: int) -> ChatThread | None: ...

    async def list_for_chat(self, chat_id: int) -> list[ChatThread]: ...

    async def rename_topic(self, chat_id: int, topic_id: int, name: str) -> None: ...


class IMessageRepository(Protocol):
    async def add(self, msg: Message) -> Message:
        """Idempotent upsert on ``(thread_id, tg_message_id)``."""
        ...

    async def get_by_id(self, message_id: int) -> Message | None: ...

    async def claim_unseen(self, chat_id: int) -> list[Message]:
        """Mark every message of the chat (any topic) not yet handed to its
        conversation as handed over, and return them oldest→newest."""
        ...

    async def release_claim(self, message_ids: Sequence[int]) -> None:
        """Undo a claim: the hand-over failed."""
        ...

    async def update_text(self, thread_id: int, tg_message_id: int, new_text: str) -> None:
        """Edited-message path: refresh ``text`` for an existing row."""
        ...

    async def newest_in_chat(self, chat_id: int, limit: int) -> list[Message]:
        """The chat's newest ``limit`` messages (every topic), oldest→newest."""
        ...

    async def last_n(self, thread_id: int, n: int) -> list[Message]:
        """The newest ``n`` messages, returned oldest→newest."""
        ...

    async def get_by_tg_id(self, thread_id: int, tg_message_id: int) -> Message | None:
        """One message by its Telegram id within a thread."""
        ...

    async def sticker_labels(self, chat_id: int) -> list[tuple[str, int]]:
        """Texts of the stickers people sent in the chat and how often, most first."""
        ...

    async def find_in_chat(self, chat_id: int, tg_message_id: int) -> Message | None:
        """One message by its Telegram id, whichever topic it is in."""
        ...

    async def prune_older_than(self, cutoff: datetime, keep_per_thread: int) -> int:
        """Delete messages sent before ``cutoff``, except each thread's newest
        ``keep_per_thread``. Returns rows deleted."""
        ...

    async def search(self, chat_id: int, query: str, limit: int) -> list[Message]:
        """Full-text search across every thread of one chat, best match first."""
        ...


class IMemoryRepository(Protocol):
    async def get(self, chat_id: int) -> ChatMemory | None: ...

    async def upsert(self, chat_id: int, content: str) -> ChatMemory: ...


class ISessionRepository(Protocol):
    async def get_or_create(self, chat_id: int) -> ChatSession: ...

    async def get_by_key(self, mcp_key: str) -> ChatSession | None: ...

    async def save_conversation(
        self, chat_id: int, acp_session_id: str | None, prompt_hash: str | None
    ) -> None: ...

    async def open_run(
        self,
        chat_id: int,
        thread_id: int,
        topic_id: int,
        trigger_tg_message_id: int | None,
        ttl_seconds: int,
    ) -> int: ...

    async def open_runs(self, chat_id: int) -> list[ReplyRun]:
        """Unexpired runs of the chat, oldest first."""
        ...

    async def runs_by_id(self, run_ids: Sequence[int]) -> list[ReplyRun]: ...

    async def bump_sent_count(self, run_id: int, by: int) -> None: ...

    async def mark_reacted(self, run_id: int) -> None:
        """agy put its own reaction on the run's trigger."""
        ...

    async def close_runs(self, run_ids: Sequence[int]) -> None: ...

    async def purge_expired(self) -> int: ...


class IScheduleRepository(Protocol):
    async def create(
        self,
        thread_id: int,
        instruction: str,
        run_at: datetime,
        cron: str | None,
        created_by: str | None,
    ) -> ScheduledTask: ...

    async def list_for_chat(self, chat_id: int) -> list[ScheduledTask]: ...

    async def get_by_id(self, task_id: int) -> ScheduledTask | None: ...

    async def get_for_chat(self, chat_id: int, task_id: int) -> ScheduledTask | None: ...

    async def update_fields(self, task_id: int, **fields: object) -> None: ...

    async def delete(self, task_id: int) -> None: ...

    async def due(self, now: datetime, limit: int) -> list[ScheduledTask]:
        """Enabled tasks whose ``run_at`` has passed, oldest first."""
        ...

    async def mark_ran(self, task_id: int, ran_at: datetime, next_run_at: datetime | None) -> None:
        """Record a fire. ``next_run_at`` None disables the task (one-off done)."""
        ...
