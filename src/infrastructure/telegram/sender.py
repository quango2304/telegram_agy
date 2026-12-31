"""Thin async wrapper over ``telegram.Bot`` for the worker.

A standalone Bot must be initialized before use (PTB v20+); we do it lazily and
keep the instance for the life of the task's event loop.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from telegram import Bot, ReplyParameters
from telegram.constants import ChatAction, FileSizeLimit
from telegram.error import BadRequest

from src.shared.logger import get_logger

logger = get_logger(__name__)

_KIND_BY_SUFFIX = {
    ".jpg": "photo",
    ".jpeg": "photo",
    ".png": "photo",
    ".webp": "photo",
    ".gif": "animation",
    ".mp4": "video",
}


def _media_kind(path: Path) -> str:
    kind = _KIND_BY_SUFFIX.get(path.suffix.lower(), "document")
    if kind == "photo" and path.stat().st_size > FileSizeLimit.PHOTOSIZE_UPLOAD:
        return "document"
    return kind


def _reply_params(message_id: int | None) -> ReplyParameters | None:
    if message_id is None:
        return None
    return ReplyParameters(message_id=message_id, allow_sending_without_reply=True)


class TelegramSender:
    def __init__(self, token: str) -> None:
        self._bot = Bot(token)
        self._ready = False

    async def _ensure(self) -> None:
        if not self._ready:
            await self._bot.initialize()
            self._ready = True

    async def close(self) -> None:
        if self._ready:
            await self._bot.shutdown()
            self._ready = False

    async def send_typing(self, chat_id: int, topic_id: int) -> None:
        await self._ensure()
        try:
            await self._bot.send_chat_action(
                chat_id, ChatAction.TYPING, message_thread_id=topic_id or None
            )
        except Exception:
            logger.warning("send_chat_action failed chat_id=%s", chat_id)

    async def set_reaction(self, chat_id: int, message_id: int, emoji: str | None) -> None:
        """React (or, with ``emoji=None``, clear our reaction). Best-effort: a
        group can restrict ``available_reactions``, and a message can be too old
        or already deleted — none of that should fail a reply."""
        await self._ensure()
        try:
            await self.react(chat_id, message_id, emoji)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "set_message_reaction failed chat_id=%s message_id=%s err=%s",
                chat_id,
                message_id,
                exc,
            )

    async def react(self, chat_id: int, message_id: int, emoji: str | None) -> None:
        await self._ensure()
        await self._bot.set_message_reaction(
            chat_id=chat_id, message_id=message_id, reaction=(emoji or None)
        )

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        await self._ensure()
        await self._bot.delete_message(chat_id=chat_id, message_id=message_id)

    async def sticker_set(self, name: str) -> list[tuple[str, str]]:
        """``(emoji, file_id)`` of every sticker in a public set."""
        await self._ensure()
        found = await self._bot.get_sticker_set(name)
        return [(s.emoji or "", s.file_id) for s in found.stickers]

    async def send_sticker(
        self, chat_id: int, file_id: str, topic_id: int, reply_to_message_id: int | None
    ) -> int:
        await self._ensure()
        msg = await self._bot.send_sticker(
            chat_id=chat_id,
            sticker=file_id,
            message_thread_id=topic_id or None,
            reply_parameters=_reply_params(reply_to_message_id),
        )
        return msg.message_id

    async def send_poll(
        self,
        chat_id: int,
        question: str,
        options: list[str],
        topic_id: int,
        *,
        anonymous: bool,
        multiple: bool,
    ) -> int:
        await self._ensure()
        msg = await self._bot.send_poll(
            chat_id=chat_id,
            question=question,
            options=options,
            is_anonymous=anonymous,
            allows_multiple_answers=multiple,
            message_thread_id=topic_id or None,
        )
        return msg.message_id

    async def stop_poll(self, chat_id: int, message_id: int) -> list[tuple[str, int]]:
        """Close one of our polls; ``(option, votes)``."""
        await self._ensure()
        poll = await self._bot.stop_poll(chat_id=chat_id, message_id=message_id)
        return [(o.text, o.voter_count) for o in poll.options]

    async def edit_text(self, chat_id: int, message_id: int, text: str) -> None:
        await self._ensure()
        await self._bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text)

    async def download_media(self, file_id: str, dest: Path, max_bytes: int) -> bool:
        """Fetch one attachment to ``dest``. Returns False (and logs) rather than
        raising: a run must still answer when the file is gone or oversized.

        Bot API ``getFile`` refuses anything over 20 MB, so the size check is
        mostly about not wasting the round trip."""
        await self._ensure()
        try:
            tg_file = await self._bot.get_file(
                file_id, read_timeout=60, connect_timeout=30, pool_timeout=30
            )
            size = tg_file.file_size or 0
            if size > max_bytes:
                logger.info("media too large file_size=%s max=%s", size, max_bytes)
                return False
            await tg_file.download_to_drive(
                custom_path=dest, read_timeout=120, connect_timeout=30, pool_timeout=30
            )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("media download failed file_id=%s err=%s", file_id[:24], exc)
            return False

    async def send_reply(
        self, chat_id: int, text: str, topic_id: int, reply_to_message_id: int | None
    ) -> int:
        await self._ensure()
        msg = await self._bot.send_message(
            chat_id=chat_id,
            text=text,
            message_thread_id=topic_id or None,
            reply_parameters=_reply_params(reply_to_message_id),
        )
        return msg.message_id

    async def send_file(
        self,
        chat_id: int,
        path: Path,
        caption: str | None,
        topic_id: int,
        reply_to_message_id: int | None,
        *,
        as_document: bool = False,
    ) -> int:
        """Pictures, GIFs and videos show in the chat like a person's would;
        anything else, or ``as_document``, goes as a file with its name."""
        await self._ensure()
        common: dict[str, Any] = {
            "chat_id": chat_id,
            "caption": caption or None,
            "message_thread_id": topic_id or None,
            "reply_parameters": _reply_params(reply_to_message_id),
            # Uploads over a slow container link routinely blow the 20s
            # default and make callers retry a file Telegram already got.
            "write_timeout": 120,
            "read_timeout": 120,
            "connect_timeout": 30,
        }
        kind = "document" if as_document else _media_kind(path)
        if kind != "document":
            send = getattr(self._bot, f"send_{kind}")
            try:
                with path.open("rb") as fh:
                    return (await send(**{kind: fh}, **common)).message_id
            except BadRequest as exc:
                # Refused, so nothing was posted: odd proportions, not really a jpg…
                logger.info("not sendable as %s, sending as a file err=%s", kind, exc)
        with path.open("rb") as fh:
            msg = await self._bot.send_document(document=fh, filename=path.name, **common)
        return msg.message_id
