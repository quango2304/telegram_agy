"""The reply worker: per-thread Redis lock, prompt, run ``agy``.

``agy`` sends the actual chat messages itself, through the ``send_chat_message``
MCP tool — this module only takes the lock, builds the prompt, runs the CLI, and
cleans up. Two entry points share one body:
- ``run_generate_reply`` — a real Telegram trigger (mention / reply / DM).
- ``run_scheduled_reply`` — a due ``scheduled_tasks`` row; the saved instruction
  plays the part of the trigger message, and the first sent message is not a
  Telegram reply to anything (``trigger_tg_id`` is ``None``).

Sync/async bridge: the Celery task body is sync, everything it needs is async.
We ``asyncio.run`` once per task and build the engine *inside that loop* — an
async engine binds to the first loop that touches it, and each task gets a new
loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import mimetypes
import re
import shutil
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import redis
from redis.exceptions import LockError

from src.delivery.telegram.parsers import is_fetchable_media, is_image_media
from src.domain.entities.message import Message
from src.domain.interfaces.unit_of_work import IUnitOfWork
from src.infrastructure.agy.agy_client_impl import AgyClient
from src.infrastructure.agy.mcp_servers import read_prompts
from src.infrastructure.agy.model_router import choose_model
from src.infrastructure.agy.prompt_builder import (
    HistoryLine,
    PendingTrigger,
    PromptAttachment,
    build_prompt,
)
from src.infrastructure.config import Settings, get_settings
from src.infrastructure.db.engine import build_engine, build_session_factory
from src.infrastructure.db.uow import SqlAlchemyUnitOfWork
from src.infrastructure.schedule.cron import LOCAL_TZ, to_local_str
from src.infrastructure.telegram.sender import TelegramSender
from src.shared.logger import get_logger
from src.shared.persona import BOT_LABEL

logger = get_logger(__name__)

UowFactory = Callable[[], IUnitOfWork]


# Newest N unanswered triggers a single locked run will answer in one agy pass.
_MAX_PENDING_PER_RUN = 10

# The one retry after a transient upstream error (see _run_reply): wait
# _RETRY_DELAY_SECONDS first, and skip it when less than _RETRY_MIN_SECONDS of
# the model's budget is left.
_RETRY_DELAY_SECONDS = 5
_RETRY_MIN_SECONDS = 60

# Errors on the routed complex model that rerun once on agy_model with its own
# full budget, when nothing was sent yet. quota: the allowance is gone for days.
# print_timeout / timeout: the complex model used its whole budget (seen with
# Argon erroring with 0 tokens until --print-timeout). model_error: the same
# thing caught early — the complex model runs with bail_on_error, so its first
# output being an error kills it at once instead of after its whole budget.
# unknown_model: agy no longer offers the complex model at all (Argon vanished
# from the account ~2026-12-01 and every complex run went silent).
# background_timeout is left out — that is a slow shell command, which the
# simple model would hit too.
_FALLBACK_ERRORS = frozenset({"quota", "print_timeout", "timeout", "model_error", "unknown_model"})


@dataclass(frozen=True)
class TriggerContext:
    thread_id: int
    chat_id: int
    topic_id: int
    trigger_name: str
    trigger_text: str
    trigger_tg_id: int | None  # None for a scheduled run — reply is not a Telegram reply
    ref_message_id: int | None = None  # DB messages.id of the trigger (None: scheduled)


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


def run_generate_reply(task: Any, message_id: int) -> None:
    asyncio.run(_dispatch(task, message_kind="message", ref_id=message_id))


def run_scheduled_reply(task: Any, scheduled_task_id: int) -> None:
    asyncio.run(_dispatch(task, message_kind="scheduled", ref_id=scheduled_task_id))


async def _dispatch(task: Any, *, message_kind: str, ref_id: int) -> None:
    settings = get_settings()
    engine = build_engine(settings.database_url)
    session_factory = build_session_factory(engine)

    def uow_factory() -> IUnitOfWork:
        return SqlAlchemyUnitOfWork(session_factory)

    redis_client = redis.Redis.from_url(settings.redis_url)
    try:
        ctx = await _resolve_context(uow_factory, message_kind, ref_id)
        if ctx is None:
            logger.warning("trigger gone kind=%s ref_id=%s", message_kind, ref_id)
            return

        # Pre-lock short-circuit: the mark only moves forward, so if an earlier
        # batched run already covered this message we can bail before even
        # queuing behind the lock (each sibling retry re-checks this).
        if ctx.ref_message_id is not None and await _already_covered(
            uow_factory, ctx.thread_id, ctx.ref_message_id
        ):
            logger.info(
                "trigger already covered by an earlier run thread_id=%s message_id=%s",
                ctx.thread_id,
                ctx.ref_message_id,
            )
            return

        lock = redis_client.lock(
            f"lock:thread:{ctx.thread_id}",
            # Outlast a full run incl. the Celery hard time limit
            # (reply_timeout_max + 180), so a SIGKILLed task can't leave the lock
            # expiring mid-run and let a second reply race in.
            timeout=settings.reply_timeout_max + 240,
            blocking=False,
        )
        if not lock.acquire(blocking=False):
            # Another reply for this thread is in flight — normal path, not an error.
            raise task.retry(countdown=5)

        try:
            if ctx.ref_message_id is not None:
                await _run_message_reply(settings, uow_factory, ctx)
            else:
                await _run_reply(
                    settings, uow_factory, ctx, pending=None, mark_after=None, scheduled=True
                )
        finally:
            # lock may have already expired — don't mask the real error
            with contextlib.suppress(LockError):
                lock.release()
    finally:
        await engine.dispose()
        redis_client.close()


async def _sent_count(uow_factory: UowFactory, session_key: str) -> int:
    """How many send/edit actions agy has made through this run's session."""
    async with uow_factory() as uow:
        active = await uow.sessions.get_active(session_key)
        return active.sent_count if active is not None else 0


async def _already_covered(uow_factory: UowFactory, thread_id: int, ref_message_id: int) -> bool:
    async with uow_factory() as uow:
        thread = await uow.threads.get_by_id(thread_id)
        mark = (thread.last_answered_message_id or 0) if thread is not None else 0
    return ref_message_id <= mark


async def _run_message_reply(
    settings: Settings, uow_factory: UowFactory, ctx: TriggerContext
) -> None:
    """Batch path for a real Telegram trigger: under the thread lock, gather
    every unanswered trigger (newest few) and answer them all in one agy run,
    then move the thread's high-water mark past them so the sibling tasks queued
    for those same messages become no-ops."""
    assert ctx.ref_message_id is not None
    async with uow_factory() as uow:
        thread = await uow.threads.get_by_id(ctx.thread_id)
        mark = (thread.last_answered_message_id or 0) if thread is not None else 0
        if ctx.ref_message_id <= mark:
            logger.info(
                "trigger already covered (post-lock) thread_id=%s message_id=%s",
                ctx.thread_id,
                ctx.ref_message_id,
            )
            return
        rows = await uow.messages.pending_triggers(ctx.thread_id, mark, _MAX_PENDING_PER_RUN)
        if not rows:
            # Flag never landed (mark_trigger raced or failed) — fall back to the
            # one message we were dispatched for.
            ref = await uow.messages.get_by_id(ctx.ref_message_id)
            if ref is None:
                logger.warning(
                    "trigger gone thread_id=%s message_id=%s", ctx.thread_id, ctx.ref_message_id
                )
                return
            rows = [ref]
        # A trigger whose run failed stays "pending" until the next run, which
        # can be the next day: on 2026-11-19 a question from the afternoon
        # before got answered under somebody else's message. Past the cutoff
        # it is skipped; the next answered run moves the mark past it.
        max_age = settings.trigger_max_age_effective
        cutoff = datetime.now(UTC) - timedelta(seconds=max_age)
        stale = [r for r in rows if r.sent_at < cutoff]
        rows = [r for r in rows if r.sent_at >= cutoff]
        if stale:
            logger.warning(
                "stale triggers skipped thread_id=%s tg_ids=%s max_age=%ss",
                ctx.thread_id,
                [r.tg_message_id for r in stale],
                max_age,
            )
        if not rows:
            return
        pending = [
            PendingTrigger(tg_message_id=r.tg_message_id, name=r.from_name or "ai đó", text=r.text)
            for r in rows
        ]
        mark_after = rows[-1].id

    await _run_reply(settings, uow_factory, ctx, pending=pending, mark_after=mark_after)


async def _resolve_context(
    uow_factory: UowFactory, message_kind: str, ref_id: int
) -> TriggerContext | None:
    async with uow_factory() as uow:
        if message_kind == "scheduled":
            sched = await uow.schedules.get_by_id(ref_id)
            if sched is None:
                return None
            instruction = sched.instruction
            created_by = sched.created_by
            thread = await uow.threads.get_by_id(sched.thread_id)
            if thread is None:
                return None
            return TriggerContext(
                thread_id=thread.id,
                chat_id=thread.chat_id,
                topic_id=thread.topic_id,
                trigger_name=created_by or "lịch hẹn",
                trigger_text=instruction,
                trigger_tg_id=None,
            )

        msg = await uow.messages.get_by_id(ref_id)
        if msg is None:
            return None
        thread = await uow.threads.get_by_id(msg.thread_id)
        if thread is None:
            return None
        return TriggerContext(
            thread_id=thread.id,
            chat_id=thread.chat_id,
            topic_id=thread.topic_id,
            trigger_name=msg.from_name or "ai đó",
            trigger_text=msg.text,
            trigger_tg_id=msg.tg_message_id,
            ref_message_id=msg.id,
        )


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


async def _pick_media(
    uow: IUnitOfWork,
    thread_id: int,
    history: Sequence[Message],
    pending: Sequence[PendingTrigger] | None,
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
    trigger_ids = [p.tg_message_id for p in (pending or [])]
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
    # Tier 3. No trigger at all (a scheduled run) means no question to
    # illustrate, so nothing is attached.
    trigger_set = set(trigger_ids)
    positions = [i for i, m in enumerate(history) if m.tg_message_id in trigger_set]
    if positions and context_messages > 0:
        start = max(0, max(positions) - context_messages)
        for msg in reversed(history[start:]):
            take(msg)
    return picked


async def _download_media(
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


async def _run_reply(
    settings: Settings,
    uow_factory: UowFactory,
    ctx: TriggerContext,
    *,
    pending: list[PendingTrigger] | None,
    mark_after: int | None,
    scheduled: bool = False,
) -> None:
    """Run ``agy``; ``agy`` itself sends every message via the ``send_chat_message``
    MCP tool (see src/delivery/mcp/server.py). This function never sends to Telegram
    except the initial typing action — if ``agy`` fails or calls no tool, the thread
    stays silent by design.

    ``pending`` (message path) is the list of unanswered triggers this run must
    reply to, one reply each; ``mark_after`` is the ``messages.id`` to advance the
    thread's high-water mark to once agy has actually sent something. Both are
    ``None`` on the scheduled path (the instruction plays the trigger), where
    ``scheduled`` is set instead so the prompt drops the "chờ tí" placeholder —
    a timer-fired run has nobody waiting on it."""
    sender = TelegramSender(settings.telegram_bot_token)
    agy = AgyClient(settings)
    session_key: str | None = None
    default_reply_to = pending[0].tg_message_id if pending else ctx.trigger_tg_id
    # Newest trigger — what we react to, and what the user is watching.
    ack_tg_id = pending[-1].tg_message_id if pending else ctx.trigger_tg_id
    media_dir: Path | None = None
    reacted = False
    try:
        async with uow_factory() as uow:
            rows = await uow.messages.last_n(ctx.thread_id, settings.context_message_limit)
            # Resolve "replied to" names within this same window only — the
            # target may have scrolled out of the last-N fetch, in which case
            # we just say nothing rather than guess.
            name_by_tg_id = {
                r.tg_message_id: (BOT_LABEL if r.is_bot_self else (r.from_name or "ai đó"))
                for r in rows
            }
            history = [
                HistoryLine(
                    r.from_name or "ai đó",
                    r.text,
                    r.is_bot_self,
                    to_local_str(r.sent_at),
                    r.tg_message_id,
                    username=r.from_username,
                    reply_to_name=name_by_tg_id.get(r.reply_to_tg_message_id)
                    if r.reply_to_tg_message_id is not None
                    else None,
                )
                for r in rows
            ]
            memory = await uow.memories.get(ctx.chat_id)
            memory_text = memory.content if memory else None
            media_rows = await _pick_media(
                uow,
                ctx.thread_id,
                rows,
                pending,
                settings.media_max_per_run,
                settings.media_context_messages,
            )
            session_key = await uow.sessions.mint(
                ctx.thread_id,
                # The same key serves a fallback run too, which can start ~8 min
                # in; it is deleted when the run ends anyway (finally below).
                max(settings.session_ttl_seconds, settings.reply_timeout_max + 120),
                trigger_tg_message_id=default_reply_to,
            )
            await uow.commit()

        await sender.send_typing(ctx.chat_id, ctx.topic_id)
        if settings.reaction_ack and ack_tg_id is not None:
            await sender.set_reaction(ctx.chat_id, ack_tg_id, settings.reaction_ack)
            reacted = True

        attachments: list[PromptAttachment] = []
        attachment_paths: list[Path] = []
        if media_rows:
            media_dir = Path(tempfile.mkdtemp(prefix="media-"))
            downloaded = await _download_media(settings, sender, media_rows, media_dir)
            attachment_paths = [p for p, _ in downloaded if p is not None]
            attachments = [a for _, a in downloaded]
            logger.info(
                "media attached thread_id=%s picked=%s downloaded=%s files=%s",
                ctx.thread_id,
                len(media_rows),
                len(attachment_paths),
                sum(1 for a in attachments if not a.is_image),
            )

        prompt = build_prompt(
            session_key=session_key,
            memory=memory_text,
            history=history,
            trigger_name=ctx.trigger_name,
            trigger_text=ctx.trigger_text,
            bot_username=settings.telegram_bot_username,
            now_local=to_local_str(datetime.now(UTC)),
            max_chars=settings.agy_prompt_max_chars,
            truncate_chars=settings.agy_message_truncate_chars,
            context_limit=settings.context_message_limit,
            extra_tools=bool(settings.composio_api_key),
            mcp_prompts=read_prompts(),
            scheduled=scheduled,
            pending=pending,
            attachments=attachments,
            time_budget_s=settings.agy_timeout_seconds,
            today=datetime.now(LOCAL_TZ).date(),
        )

        n_pending = len(pending) if pending else 0
        label = f"thread_id={ctx.thread_id}"
        logger.info(
            "reply start %s kind=%s pending=%s trigger_tg_ids=%s history=%s memory_chars=%s "
            "media=%s prompt_chars=%s",
            label,
            "scheduled" if scheduled else "message",
            n_pending,
            [p.tg_message_id for p in pending] if pending else [ctx.trigger_tg_id],
            len(history),
            len(memory_text or ""),
            len(attachment_paths),
            len(prompt),
        )

        # After the 👀 went out, so the user sees the bot picked it up while Jev
        # decides. Never raises; any router trouble means agy_model.
        # Logs its own `model routed` line (what was asked, the pick, p_complex).
        choice = await choose_model(
            settings,
            history=history,
            pending=pending,
            trigger_name=ctx.trigger_name,
            trigger_text=ctx.trigger_text,
            label=label,
        )

        # The complex model has somewhere to fall back to, so it is killed as
        # soon as its first output is an error (see _FALLBACK_ERRORS).
        can_fall_back = choice.model != settings.agy_model
        result = await agy.run(
            prompt,
            attachments=attachment_paths,
            timeout_s=choice.timeout_s,
            model=choice.model,
            label=label,
            bail_on_error=can_fall_back,
        )
        sent = await _sent_count(uow_factory, session_key)

        # One retry for an upstream blip (Gemini 503/429), and only when nothing
        # reached the chat yet — otherwise the rerun would repeat what was sent.
        # Same model; it gets what is left of that model's budget so the whole
        # task stays under the Celery soft limit.
        remaining = choice.timeout_s - int(result.elapsed_s)
        if result.error == "transient" and sent == 0 and remaining >= _RETRY_MIN_SECONDS:
            logger.warning(
                "agy transient failure; retrying once %s wait=%ss budget=%ss",
                label,
                _RETRY_DELAY_SECONDS,
                remaining,
            )
            await asyncio.sleep(_RETRY_DELAY_SECONDS)
            result = await agy.run(
                prompt,
                attachments=attachment_paths,
                timeout_s=remaining - _RETRY_DELAY_SECONDS,
                model=choice.model,
                label=f"{label} retry=1",
                bail_on_error=can_fall_back,
            )
            sent = await _sent_count(uow_factory, session_key)

        # The routed complex model gave up (quota spent, its whole budget
        # gone, an error before any output, or agy no longer knowing the
        # model) before anything reached the chat: answering on the default
        # model beats a silent thread. It gets its own full budget — the
        # Celery limits and lock are sized for complex + default
        # (reply_timeout_max).
        # The same failure on the default model itself has nowhere to go.
        if result.error in _FALLBACK_ERRORS and sent == 0 and can_fall_back:
            logger.warning(
                "agy falling back %s reason=%s from=%s to=%s budget=%ss",
                label,
                result.error,
                choice.model,
                settings.agy_model,
                settings.agy_timeout_seconds,
            )
            result = await agy.run(
                prompt,
                attachments=attachment_paths,
                timeout_s=settings.agy_timeout_seconds,
                model=settings.agy_model,
                label=f"{label} fallback=1",
            )
            sent = await _sent_count(uow_factory, session_key)

        failed = not result.ok or sent == 0
        if not result.ok and sent > 0:
            # The worst case for the user: typically a "chờ tí" went out and
            # then the run died. The 😴 is the trace of the failure, but the
            # mark still moves (below): re-running the request on the next
            # trigger meant another "chờ tí" and, for the slow asks that cause
            # this, usually another timeout.
            logger.error(
                "agy failed after sending; thread left hanging %s error=%s pending=%s sent=%s "
                "elapsed=%.0fs",
                label,
                result.error,
                n_pending,
                sent,
                result.elapsed_s,
            )
        elif not result.ok:
            logger.error(
                "agy failed; thread left silent %s error=%s pending=%s elapsed=%.0fs",
                label,
                result.error,
                n_pending,
                result.elapsed_s,
            )
        elif sent == 0:
            logger.warning(
                "agy called no send tool; thread left silent %s pending=%s elapsed=%.0fs",
                label,
                n_pending,
                result.elapsed_s,
            )
        else:
            logger.info(
                "reply sent %s pending=%s sent=%s elapsed=%.0fs",
                label,
                n_pending,
                sent,
                result.elapsed_s,
            )
            # The reply itself is now the acknowledgement, so drop the 👀.
            if reacted and ack_tg_id is not None:
                await sender.set_reaction(ctx.chat_id, ack_tg_id, None)
        # On a failure the reaction is the only trace that the bot saw the
        # message at all (the thread stays silent by design). 👀 alone reads as
        # "still working" forever — the group took it for "out of tokens" — so
        # it is swapped for reaction_failed: "gave up".
        if failed and reacted and ack_tg_id is not None and settings.reaction_failed:
            await sender.set_reaction(ctx.chat_id, ack_tg_id, settings.reaction_failed)
        # Anything that reached the chat counts as answered, even if the run
        # then failed — the next trigger must not redo it. Only a run that sent
        # nothing leaves these messages for the next one to pick up.
        if sent > 0 and mark_after is not None:
            async with uow_factory() as uow:
                await uow.threads.bump_last_answered(ctx.thread_id, mark_after)
                await uow.commit()
    finally:
        if media_dir is not None:
            shutil.rmtree(media_dir, ignore_errors=True)
        if session_key is not None:
            try:
                async with uow_factory() as uow:
                    await uow.sessions.delete(session_key)
                    await uow.commit()
            except Exception:
                logger.warning("session cleanup failed thread_id=%s", ctx.thread_id)
        await sender.close()
