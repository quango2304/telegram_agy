"""PTB message handler — an entry point only.

Parse the update into a command, decide whether it asks for a reply, hand it to
the ingest use case, then enqueue the reply. A failure storing one message is logged and
swallowed so the poll loop keeps running.
"""

from __future__ import annotations

from dataclasses import replace

from telegram import Update
from telegram.ext import ContextTypes

from src.application.ingest.commands import IncomingMessage, IngestResult
from src.application.ingest.ingest_handler import IngestHandler
from src.delivery.telegram.parsers import to_incoming_message
from src.delivery.telegram.triggers import is_trigger
from src.infrastructure.tasks import generate_reply
from src.shared.logger import get_logger

logger = get_logger(__name__)


class TelegramMessageHandler:
    def __init__(
        self,
        ingest_handler: IngestHandler,
        bot_id: int,
        bot_username: str,
    ) -> None:
        self._ingest = ingest_handler
        self._bot_id = bot_id
        self._bot_username = bot_username

    async def on_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        cmd = to_incoming_message(update)
        message = update.effective_message
        if cmd is None or message is None:
            return
        if not cmd.is_edit:
            cmd = replace(cmd, is_trigger=is_trigger(message, self._bot_id, self._bot_username))

        try:
            result = await self._ingest.ingest(cmd)
        except Exception:
            chat = update.effective_chat
            msg = update.effective_message
            logger.exception(
                "ingest failed",
                extra={
                    "chat_id": chat.id if chat else None,
                    "message_id": msg.message_id if msg else None,
                },
            )
            return

        self._after_ingest(cmd, result)

    async def on_topic_change(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """A topic was created or renamed: keep its name for the prompt."""
        message = update.effective_message
        if message is None or not message.message_thread_id:
            return
        change = message.forum_topic_created or message.forum_topic_edited
        if change is None or not change.name:  # an icon-only edit has no name
            return
        try:
            await self._ingest.rename_topic(message.chat_id, message.message_thread_id, change.name)
        except Exception:
            logger.exception("topic rename failed", extra={"chat_id": message.chat_id})

    def _after_ingest(self, cmd: IncomingMessage, result: IngestResult) -> None:
        """Celery dispatch. Only the DB row id is enqueued — the worker reads
        everything else at execution time."""
        # Edits never trigger a reply.
        if result.is_edit or result.message_id is None or not cmd.is_trigger:
            return
        generate_reply.apply_async(args=[result.message_id], queue="replies")
        logger.info(
            "reply enqueued",
            extra={"message_id": result.message_id, "thread_id": result.thread_id},
        )
