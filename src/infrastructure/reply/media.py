"""Choosing and fetching the images and files a turn gets. See docs/media.md."""

from __future__ import annotations

import mimetypes
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from src.delivery.telegram.parsers import is_fetchable_media, is_image_media
from src.domain.entities.message import Message
from src.domain.interfaces.unit_of_work import IUnitOfWork
from src.infrastructure.agy.prompt_builder import PendingTrigger, PromptAttachment
from src.infrastructure.config import Settings
from src.infrastructure.telegram.sender import TelegramSender


@dataclass(frozen=True)
class MediaPick:
    """A chosen attachment, flattened to primitives.

    The UoW rolls back on exit, which expires every ORM instance it loaded — so
    anything needed after the session closes must be copied out inside the block
    (house rule; see SqlAlchemyUnitOfWork.__aexit__).
    """

    file_id: str
    tg_message_id: int
    from_name: str
    caption: str
    file_name: str
    kind: str = "photo"
    is_image: bool = True
    # What the sender called it (documents only) — the workdir copy gets a
    # generated name, so this is what an upload to Drive should use.
    original_name: str | None = None


_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


# Mimes Python's table may not know; anything else unknown becomes ``.bin``.
_DOC_EXT_BY_MIME = {
    "application/epub+zip": ".epub",
    "application/x-mobipocket-ebook": ".mobi",
    "application/vnd.amazon.ebook": ".azw",
}


def _attachment_name(msg: Message, *, is_image: bool) -> str:
    """A predictable, shell-safe basename agy can reference in the workdir.

    Never the sender's own filename: agy loads ``AGENTS.md``/``GEMINI.md`` from
    its cwd as hard workspace rules, so a group member sending a file called
    that would be writing the bot's rules. Only the extension is kept.

    For an image the extension is a guess from the stored mime and is corrected
    after download by ``_sniff_ext`` — a sticker thumbnail may be webp or jpg
    whatever we assumed."""
    ext = ""
    if msg.media_file_name and "." in msg.media_file_name:
        ext = "." + _SAFE_NAME.sub("", msg.media_file_name.rsplit(".", 1)[1])[:8].lower()
    if ext in ("", "."):
        ext = ""
        mime = (msg.media_mime or "").lower()
        if is_image and "/" in mime:
            ext = "." + _SAFE_NAME.sub("", mime.split("/", 1)[1])[:8].lower()
        elif mime:
            ext = _DOC_EXT_BY_MIME.get(mime) or mimetypes.guess_extension(mime) or ""
    if not is_image:
        return f"file_{msg.tg_message_id}{ext if len(ext) > 1 else '.bin'}"
    prefix = "sticker" if msg.media_kind == "sticker" else "anh"
    return f"{prefix}_{msg.tg_message_id}{ext if len(ext) > 1 else '.jpg'}"


def _sniff_ext(path: Path) -> str | None:
    """The real image type from the file's magic bytes, or ``None``.

    Telegram documents a sticker thumbnail as "``.WEBP`` or ``.JPG``" without
    saying which, and a document's declared mime can be wrong. agy picks the
    decoder by extension, so a jpeg named ``.webp`` simply fails to open."""
    with path.open("rb") as fh:  # 12 bytes, not the whole 20 MB
        head = fh.read(12)
    if head[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    return None


async def pick_media(
    uow: IUnitOfWork,
    thread_id: int,
    history: Sequence[Message],
    pending: Sequence[PendingTrigger],
    limit: int,
    context_messages: int,
) -> list[MediaPick]:
    """Which images and files this run should actually fetch, in priority order:

    1. an image on a trigger message itself ("@bot cái này là gì" + photo),
    2. an image on the message a trigger replies to — someone replies to *that*
       photo, however old it is,
    3. otherwise any image or sticker among the last ``context_messages``
       messages before the newest trigger, newest first, plus anything that
       landed after it. That
       covers "photo, a comment, then @bot about it" minutes later in a slow
       chat, and an album (one captioned message plus N bare image messages, all
       at the same instant — some sorted after the trigger).

    Tier 3 counts messages, not seconds: prod missed a photo two messages and
    three minutes before an @-mention under the old 60s window. Stickers count
    like photos.

    A non-image document (epub, pdf…) goes through the same tiers: it is fetched
    so agy can upload or forward it, not to be looked at.

    Bounded by ``limit`` because every image costs real input tokens, and every
    file a download of up to 20 MB.
    """
    if limit <= 0:
        return []

    by_tg = {m.tg_message_id: m for m in history}
    trigger_ids = [p.tg_message_id for p in pending]
    picked: list[MediaPick] = []
    seen: set[int] = set()

    def take(msg: Message | None) -> None:
        if (
            msg is not None
            and msg.id not in seen
            and msg.media_file_id
            and is_fetchable_media(msg.media_kind, msg.media_mime)
            and len(picked) < limit
        ):
            seen.add(msg.id)
            is_image = is_image_media(msg.media_kind, msg.media_mime)
            picked.append(
                MediaPick(
                    file_id=msg.media_file_id,
                    tg_message_id=msg.tg_message_id,
                    from_name=msg.from_name or "ai đó",
                    caption=msg.text,
                    file_name=_attachment_name(msg, is_image=is_image),
                    kind=msg.media_kind or "photo",
                    is_image=is_image,
                    original_name=None if is_image else msg.media_file_name,
                )
            )

    for tg_id in reversed(trigger_ids):  # newest trigger first
        take(by_tg.get(tg_id))
    for tg_id in reversed(trigger_ids):
        trigger = by_tg.get(tg_id)
        if trigger is not None and trigger.reply_to_tg_message_id:
            target = by_tg.get(trigger.reply_to_tg_message_id)
            if target is None:
                # Older than the prompt window but still in retention.
                target = await uow.messages.get_by_tg_id(thread_id, trigger.reply_to_tg_message_id)
            take(target)
    # Tier 3.
    trigger_set = set(trigger_ids)
    positions = [i for i, m in enumerate(history) if m.tg_message_id in trigger_set]
    if positions and context_messages > 0:
        start = max(0, max(positions) - context_messages)
        for msg in reversed(history[start:]):
            take(msg)
    return picked


async def download_media(
    settings: Settings, sender: TelegramSender, picks: Sequence[MediaPick], dest_dir: Path
) -> list[tuple[Path | None, PromptAttachment]]:
    """Fetch each pick. A failed download is never fatal — the run still
    answers, just without that file.

    A failed *image* is dropped silently. A failed *document* is still returned
    (``path`` is ``None``) so the prompt can say it could not be fetched: with
    only ``[file: …]`` in the history, agy once spent 436s hunting Drive and the
    web for a book that was simply never handed over."""
    out: list[tuple[Path | None, PromptAttachment]] = []
    max_bytes = settings.media_max_download_mb * 1024 * 1024
    for pick in picks:
        path = dest_dir / pick.file_name
        if not await sender.download_media(pick.file_id, path, max_bytes):
            if not pick.is_image:
                out.append(
                    (
                        None,
                        PromptAttachment(
                            file_name=pick.file_name,
                            sender=pick.from_name,
                            tg_message_id=pick.tg_message_id,
                            caption=pick.caption,
                            kind=pick.kind,
                            is_image=False,
                            original_name=pick.original_name,
                            missing=True,
                        ),
                    )
                )
            continue
        name = pick.file_name
        real_ext = _sniff_ext(path) if pick.is_image else None
        if real_ext and not name.endswith(real_ext):
            renamed = path.with_suffix(real_ext)
            path.rename(renamed)
            path, name = renamed, renamed.name
        out.append(
            (
                path,
                PromptAttachment(
                    file_name=name,
                    sender=pick.from_name,
                    tg_message_id=pick.tg_message_id,
                    caption=pick.caption,
                    kind=pick.kind,
                    is_image=pick.is_image,
                    original_name=pick.original_name,
                ),
            )
        )
    return out
