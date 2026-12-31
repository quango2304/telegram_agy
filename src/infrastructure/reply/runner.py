"""The reply worker: hand new messages to the chat's ``agy`` conversation.

One conversation per chat, so at most one turn per chat at a time. A trigger
(mention / reply / DM) or a due scheduled task either **starts** a turn, or —
when one is already running, whatever topic it is about — **joins** it: the
running ``agy`` reads the new messages after its current step and deals with them
before going on. Nobody queues behind a slow job.

Two Redis locks per chat:
- ``lock:turn`` is held by the task that started the turn, until it is over, and
  kept alive by a heartbeat so a killed worker frees the chat within a minute.
- ``lock:handover`` is held while messages are collected and handed over, so two
  tasks can't interleave.

``agy`` sends the chat messages itself, through the MCP tools. This module never
posts anything except reactions and the typing action: if a turn fails, the
thread stays silent by design.

Sync/async bridge: the Celery task body is sync, everything it needs is async.
We ``asyncio.run`` once per task and build the engine *inside that loop* — an
async engine binds to the first loop that touches it.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import shutil
import tempfile
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import redis
from redis.exceptions import LockError, RedisError

from src.domain.entities.message import Message
from src.domain.interfaces.unit_of_work import IUnitOfWork
from src.infrastructure.agy.agent_client import AgentClient
from src.infrastructure.agy.prompt_builder import (
    HistoryLine,
    PendingTrigger,
    ScheduledJob,
    build_instructions,
    build_turn,
    topic_label,
)
from src.infrastructure.agy.turn import TurnRequest, TurnResult
from src.infrastructure.config import Settings, get_settings
from src.infrastructure.db.engine import build_engine, build_session_factory
from src.infrastructure.db.uow import SqlAlchemyUnitOfWork
from src.infrastructure.reply.media import MediaPick, download_media, pick_media
from src.infrastructure.schedule.cron import LOCAL_TZ, to_local_str
from src.infrastructure.telegram.sender import TelegramSender
from src.shared.logger import get_logger
from src.shared.persona import BOT_LABEL

logger = get_logger(__name__)

UowFactory = Callable[[], IUnitOfWork]

# Newest N new triggers one hand-over asks agy to answer.
_MAX_PENDING = 10
_RETRY_SECONDS = 3
_TYPING_SECONDS = 4
_TURN_LOCK_TTL = 60
_HEARTBEAT_SECONDS = 15
# Covers downloading MEDIA_MAX_PER_RUN attachments.
_HANDOVER_LOCK_TTL = 300
_TRANSIENT_WAIT_SECONDS = 5

# After these the conversation may well contain the messages, so they are not
# handed over a second time. Any other failure gives them back to the next turn.
_DELIVERED_ANYWAY = frozenset({"timeout", "agent_lost"})


@dataclass(frozen=True)
class Origin:
    """What a Celery task was enqueued for."""

    chat_id: int
    thread_id: int
    message_id: int | None = None
    job: ScheduledJob | None = None


@dataclass(frozen=True)
class Handover:
    """Everything one hand-over needs, as primitives (house rule: ORM instances
    expire when their UoW block closes)."""

    slot: int
    session_id: str | None
    prompt_hash: str | None
    mcp_key: str
    memory: str | None
    messages: tuple[HistoryLine, ...]
    skipped: int
    pending: tuple[PendingTrigger, ...]
    media: tuple[MediaPick, ...]
    claimed: tuple[int, ...]
    run_ids: tuple[int, ...]


def run_generate_reply(task: Any, message_id: int) -> None:
    asyncio.run(_dispatch(task, message_id=message_id))


def run_scheduled_reply(task: Any, scheduled_task_id: int) -> None:
    asyncio.run(_dispatch(task, scheduled_task_id=scheduled_task_id))


async def _dispatch(
    task: Any, *, message_id: int | None = None, scheduled_task_id: int | None = None
) -> None:
    settings = get_settings()
    engine = build_engine(settings.database_url)
    session_factory = build_session_factory(engine)
    redis_client = redis.Redis.from_url(settings.redis_url)
    sender = TelegramSender(settings.telegram_bot_token)
    try:
        reply = _Reply(settings, lambda: SqlAlchemyUnitOfWork(session_factory), sender)
        origin = await reply.resolve(message_id, scheduled_task_id)
        if origin is None:
            return
        handover = redis_client.lock(
            f"lock:handover:{origin.chat_id}", timeout=_HANDOVER_LOCK_TTL, blocking=False
        )
        turn = redis_client.lock(
            f"lock:turn:{origin.chat_id}", timeout=_TURN_LOCK_TTL, blocking=False
        )
        if not handover.acquire():
            raise task.retry(countdown=_RETRY_SECONDS)
        try:
            if not turn.acquire():
                if not await reply.join(origin):
                    # The turn ended just now, or is not up yet.
                    raise task.retry(countdown=_RETRY_SECONDS)
                return
            async with _kept_alive(turn):
                if not await reply.start(origin, handed_over=lambda: _release(handover)):
                    raise task.retry(countdown=_RETRY_SECONDS)
        finally:
            _release(handover)
    finally:
        await sender.close()
        await engine.dispose()
        redis_client.close()


def _release(lock: Any) -> None:
    with contextlib.suppress(LockError):  # expired, or already released
        lock.release()


@contextlib.asynccontextmanager
async def _kept_alive(lock: Any) -> AsyncIterator[None]:
    async def beat() -> None:
        while True:
            await asyncio.sleep(_HEARTBEAT_SECONDS)
            try:
                lock.reacquire()
            except RedisError as exc:
                logger.warning("turn lock heartbeat failed err=%s", exc)

    task = asyncio.create_task(beat())
    try:
        yield
    finally:
        task.cancel()
        _release(lock)


class _Reply:
    def __init__(self, settings: Settings, uow: UowFactory, sender: TelegramSender) -> None:
        self._s = settings
        self._uow = uow
        self._sender = sender
        self._agent = AgentClient(settings)

    # ---- collecting ------------------------------------------------------

    async def resolve(self, message_id: int | None, scheduled_task_id: int | None) -> Origin | None:
        """``None`` when there is nothing left to do."""
        async with self._uow() as uow:
            if message_id is not None:
                msg = await uow.messages.get_by_id(message_id)
                if msg is None:
                    logger.warning("trigger gone message_id=%s", message_id)
                    return None
                if msg.in_session:
                    logger.info("trigger already handed over message_id=%s", message_id)
                    return None
                thread = await uow.threads.get_by_id(msg.thread_id)
                if thread is None:
                    return None
                return Origin(thread.chat_id, thread.id, message_id=message_id)
            assert scheduled_task_id is not None
            sched = await uow.schedules.get_by_id(scheduled_task_id)
            thread = await uow.threads.get_by_id(sched.thread_id) if sched else None
            if sched is None or thread is None:
                logger.warning("scheduled task gone id=%s", scheduled_task_id)
                return None
            topics = await uow.threads.list_for_chat(thread.chat_id)
            forum = any(t.topic_id for t in topics)
            job = ScheduledJob(
                instruction=sched.instruction,
                requested_by=sched.created_by or "ai đó",
                topic_id=thread.topic_id,
                topic=topic_label(thread.topic_id, thread.topic_name) if forum else "",
            )
            return Origin(thread.chat_id, thread.id, job=job)

    async def _collect(self, origin: Origin, *, joining: bool) -> Handover | None:
        """Claim every message the conversation hasn't seen and open a run per
        thing to answer. ``None``: nothing (fresh) to answer, nothing claimed."""
        s = self._s
        async with self._uow() as uow:
            session = await uow.sessions.get_or_create(origin.chat_id)
            topics = {t.id: t for t in await uow.threads.list_for_chat(origin.chat_id)}
            forum = any(t.topic_id for t in topics.values())
            labels = {
                t.id: topic_label(t.topic_id, t.topic_name) if forum else ""
                for t in topics.values()
            }
            new = await uow.messages.claim_unseen(origin.chat_id)

            # A trigger whose turn failed waits for the next one, which can be
            # the next day: on 2026-11-19 a question from the afternoon before
            # got answered under somebody else's message.
            cutoff = datetime.now(UTC) - timedelta(seconds=s.trigger_max_age_effective)
            triggers = [m for m in new if m.is_trigger]
            fresh = [m for m in triggers if m.sent_at >= cutoff][-_MAX_PENDING:]
            stale = [m.tg_message_id for m in triggers if m.sent_at < cutoff]
            if stale:
                logger.warning(
                    "stale triggers skipped chat_id=%s tg_ids=%s max_age=%ss",
                    origin.chat_id,
                    stale,
                    s.trigger_max_age_effective,
                )
            if not fresh and origin.job is None:
                return None  # the claim rolls back

            # No id yet: the conversation starts with recent history. Not when
            # joining: the turn being joined is the one that brought it.
            starting = session.acp_session_id is None and not joining
            shown = (
                await uow.messages.newest_in_chat(origin.chat_id, s.session_catchup_limit)
                if starting
                else new[-s.session_catchup_limit :]
            )
            pending = tuple(
                PendingTrigger(
                    tg_message_id=m.tg_message_id,
                    name=m.from_name or "ai đó",
                    text=m.text,
                    topic_id=topics[m.thread_id].topic_id,
                    topic=labels[m.thread_id],
                )
                for m in fresh
            )
            media = await self._pick_media(uow, fresh, pending)
            memory = await uow.memories.get(origin.chat_id)

            ttl = s.reply_timeout_max + 300
            targets: list[tuple[int, int | None]] = [(m.thread_id, m.tg_message_id) for m in fresh]
            if origin.job is not None:
                targets.append((origin.thread_id, None))
            run_ids = [
                await uow.sessions.open_run(
                    origin.chat_id, thread_id, topics[thread_id].topic_id, tg_id, ttl
                )
                for thread_id, tg_id in targets
            ]
            handover = Handover(
                slot=session.id,
                session_id=session.acp_session_id,
                prompt_hash=session.prompt_hash,
                mcp_key=session.mcp_key,
                memory=memory.content if memory else None,
                messages=_history(shown, labels, {t.id: t.topic_id for t in topics.values()}),
                skipped=0 if starting else len(new) - len(shown),
                pending=pending,
                media=tuple(media),
                claimed=tuple(m.id for m in new),
                run_ids=tuple(run_ids),
            )
            await uow.commit()
        return handover

    async def _pick_media(
        self, uow: IUnitOfWork, fresh: Sequence[Message], pending: Sequence[PendingTrigger]
    ) -> list[MediaPick]:
        """Newest trigger's topic first; the budget is shared."""
        picks: list[MediaPick] = []
        threads = list(dict.fromkeys(m.thread_id for m in reversed(fresh)))
        for thread_id in threads:
            history = await uow.messages.last_n(thread_id, self._s.context_message_limit)
            ids = {m.tg_message_id for m in fresh if m.thread_id == thread_id}
            picks += await pick_media(
                uow,
                thread_id,
                history,
                [p for p in pending if p.tg_message_id in ids],
                self._s.media_max_per_run - len(picks),
                self._s.media_context_messages,
            )
        return picks

    async def _undo(self, handover: Handover) -> None:
        async with self._uow() as uow:
            await uow.messages.release_claim(handover.claimed)
            await uow.sessions.close_runs(handover.run_ids)
            await uow.commit()

    async def _acknowledge(self, origin: Origin, handover: Handover) -> None:
        if self._s.reaction_ack:
            for p in handover.pending:
                await self._sender.set_reaction(
                    origin.chat_id, p.tg_message_id, self._s.reaction_ack
                )

    @contextlib.asynccontextmanager
    async def _written(
        self, origin: Origin, handover: Handover, *, joining: bool
    ) -> AsyncIterator[tuple[str, tuple[str, ...]]]:
        """The text and attachment paths of a hand-over. The files live in a
        volume shared with the agent, which copies them."""
        folder: Path | None = None
        try:
            attachments = []
            paths: list[str] = []
            if handover.media:
                folder = Path(tempfile.mkdtemp(prefix="media-", dir=self._s.media_dir))
                fetched = await download_media(self._s, self._sender, handover.media, folder)
                attachments = [a for _, a in fetched]
                paths = [str(p) for p, _ in fetched if p is not None]
                logger.info(
                    "media attached chat_id=%s picked=%s downloaded=%s",
                    origin.chat_id,
                    len(handover.media),
                    len(paths),
                )
            text = build_turn(
                messages=handover.messages,
                pending=handover.pending,
                job=origin.job,
                memory=handover.memory,
                attachments=attachments,
                bot_username=self._s.telegram_bot_username,
                now_local=to_local_str(datetime.now(UTC)),
                today=datetime.now(LOCAL_TZ).date(),
                max_chars=self._s.agy_prompt_max_chars,
                truncate_chars=self._s.agy_message_truncate_chars,
                starting=handover.session_id is None,
                joining=joining,
                skipped=handover.skipped,
            )
            yield text, tuple(paths)
        finally:
            if folder is not None:
                shutil.rmtree(folder, ignore_errors=True)

    # ---- the two ways in -------------------------------------------------

    async def join(self, origin: Origin) -> bool:
        """Give the new messages to the turn that is running. ``False`` when
        there turned out to be none; then nothing has changed."""
        handover = await self._collect(origin, joining=True)
        if handover is None:
            return True
        joined = False
        try:
            async with self._written(origin, handover, joining=True) as (text, files):
                joined = await self._agent.steer(origin.chat_id, text, files, handover.run_ids)
        finally:
            if not joined:
                await self._undo(handover)
        if joined:
            logger.info(
                "joined running turn chat_id=%s triggers=%s scheduled=%s",
                origin.chat_id,
                [p.tg_message_id for p in handover.pending],
                origin.job is not None,
            )
            await self._acknowledge(origin, handover)
        return joined

    async def start(self, origin: Origin, *, handed_over: Callable[[], None]) -> bool:
        """Run a turn to its end. ``handed_over`` is called once later messages
        may try to join. ``False``: the agent is restarting, or busy with a
        turn whose worker died; try again."""
        handover = await self._collect(origin, joining=False)
        if handover is None:
            return True
        handed_over()
        typing = asyncio.create_task(self._keep_typing(origin.chat_id))
        try:
            return await self._run(origin, handover)
        except Exception:
            await self._undo(handover)  # don't lose the messages with the task
            raise
        finally:
            typing.cancel()

    async def _keep_typing(self, chat_id: int) -> None:
        """ "typing…" in every topic waiting for an answer, for as long as the turn
        runs. Telegram drops it after 5s, or when a message arrives."""
        while True:
            try:
                async with self._uow() as uow:
                    topics = {r.topic_id for r in await uow.sessions.open_runs(chat_id)}
                for topic_id in topics:
                    await self._sender.send_typing(chat_id, topic_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("typing failed chat_id=%s err=%s", chat_id, exc)
            await asyncio.sleep(_TYPING_SECONDS)

    async def _run(self, origin: Origin, handover: Handover) -> bool:
        await self._acknowledge(origin, handover)
        label = f"chat_id={origin.chat_id}"
        logger.info(
            "reply start %s kind=%s triggers=%s topics=%s messages=%s skipped=%s session=%s",
            label,
            "message" if origin.job is None else "scheduled",
            [p.tg_message_id for p in handover.pending],
            sorted({p.topic_id for p in handover.pending}),
            len(handover.messages),
            handover.skipped,
            handover.session_id or "new",
        )
        result = await self._turn(origin, handover, label)
        if result.error == "session_lost":
            # Also when it can't be redone now: the next turn needs a fresh one.
            logger.error("conversation lost, starting a new one %s", label)
            async with self._uow() as uow:
                await uow.sessions.save_conversation(origin.chat_id, None, None)
                recent = await uow.messages.newest_in_chat(
                    origin.chat_id, self._s.session_catchup_limit
                )
                topics = await uow.threads.list_for_chat(origin.chat_id)
                forum = any(t.topic_id for t in topics)
                lines = _history(
                    recent,
                    {t.id: topic_label(t.topic_id, t.topic_name) if forum else "" for t in topics},
                    {t.id: t.topic_id for t in topics},
                )
                await uow.commit()
            # Redoing it would repeat what was sent, or drop what was steered in.
            if not result.steered_run_ids and not await self._sent(handover.run_ids):
                handover = replace(
                    handover, session_id=None, prompt_hash=None, messages=lines, skipped=0
                )
                result = await self._turn(origin, handover, label)
        if result.error in ("busy", "agent_down"):
            await self._undo(handover)
            return False
        await self._finish(origin, handover, result, label)
        return True

    async def _turn(self, origin: Origin, handover: Handover, label: str) -> TurnResult:
        s = self._s
        instructions = build_instructions(
            composio=bool(s.composio_api_key),
            outbox=s.chat_outbox(s.chat_uid(handover.slot)),
            time_budget_s=s.agy_timeout_seconds,
        )
        digest = hashlib.sha256(instructions.encode()).hexdigest()[:32]
        current = handover.session_id is not None and handover.prompt_hash == digest
        async with self._written(origin, handover, joining=False) as (text, files):
            request = TurnRequest(
                chat_id=origin.chat_id,
                slot=handover.slot,
                session_id=handover.session_id,
                mcp_key=handover.mcp_key,
                instructions=None if current else instructions,
                text=text,
                files=files,
                run_ids=handover.run_ids,
                timeout_s=s.agy_timeout_seconds,
                label=label,
            )
            result = await self._agent.run_turn(request)
            await self._remember(origin.chat_id, result, digest)
            # One retry for an upstream blip, and only when nothing reached the
            # chat yet — otherwise the rerun would repeat what was sent.
            if (
                result.error == "transient"
                and not result.steered_run_ids
                and not await self._sent(handover.run_ids)
            ):
                logger.warning("transient failure; retrying once %s", label)
                await asyncio.sleep(_TRANSIENT_WAIT_SECONDS)
                if result.session_id is not None:
                    request = replace(request, session_id=result.session_id, instructions=None)
                result = await self._agent.run_turn(request)
                await self._remember(origin.chat_id, result, digest)
        return result

    async def _remember(self, chat_id: int, result: TurnResult, digest: str) -> None:
        if result.session_id is None:
            return
        async with self._uow() as uow:
            await uow.sessions.save_conversation(chat_id, result.session_id, digest)
            await uow.commit()

    async def _sent(self, run_ids: Sequence[int]) -> int:
        async with self._uow() as uow:
            return sum(r.sent_count for r in await uow.sessions.runs_by_id(run_ids))

    async def _finish(
        self, origin: Origin, handover: Handover, result: TurnResult, label: str
    ) -> None:
        async with self._uow() as uow:
            if result.error == "agent_lost":  # it couldn't say who had joined
                rows = await uow.sessions.open_runs(origin.chat_id)
            else:
                rows = await uow.sessions.runs_by_id(handover.run_ids + result.steered_run_ids)
            runs = [(r.id, r.topic_id, r.trigger_tg_message_id, r.sent_count) for r in rows]
            reacted = {r.id for r in rows if r.reacted}
        sent = sum(count for *_, count in runs)
        answered = {topic_id for _, topic_id, _, count in runs if count > 0}

        summary = (
            f"{label} error={result.error or '-'} runs={len(runs)} sent={sent} "
            f"steered={len(result.steered_run_ids)} elapsed={result.elapsed_s:.0f}s"
        )
        if not result.ok and sent:
            logger.error("agy failed after sending; thread left hanging %s", summary)
        elif not result.ok:
            logger.error("agy failed; thread left silent %s", summary)
        elif not sent:
            logger.warning("agy called no send tool; thread left silent %s", summary)
        else:
            logger.info("reply sent %s", summary)

        # On success the reply is the acknowledgement, so the 👀 goes. On a
        # failure the reaction is the only trace that the bot saw the message (a
        # failed turn stays silent), and a 👀 alone reads as "still working".
        for run_id, topic_id, tg_id, _ in runs:
            if tg_id is None or not self._s.reaction_ack:
                continue
            if result.ok and run_id in reacted:
                continue  # agy's own reaction took the place of the 👀
            if result.ok and topic_id in answered:
                await self._sender.set_reaction(origin.chat_id, tg_id, None)
            elif self._s.reaction_failed:
                await self._sender.set_reaction(origin.chat_id, tg_id, self._s.reaction_failed)

        async with self._uow() as uow:
            await uow.sessions.close_runs([run_id for run_id, *_ in runs])
            if not result.ok and not sent and result.error not in _DELIVERED_ANYWAY:
                await uow.messages.release_claim(handover.claimed)
            await uow.commit()


def _history(
    rows: Sequence[Message], labels: dict[int, str], topic_ids: dict[int, int]
) -> tuple[HistoryLine, ...]:
    names = {
        r.tg_message_id: BOT_LABEL if r.is_bot_self else (r.from_name or "ai đó") for r in rows
    }
    lines = []
    for r in rows:
        reply_to = r.reply_to_tg_message_id
        # In a forum every plain message "replies" to its topic's root.
        if reply_to == topic_ids[r.thread_id]:
            reply_to = None
        lines.append(
            HistoryLine(
                r.from_name or "ai đó",
                r.text,
                r.is_bot_self,
                to_local_str(r.sent_at),
                r.tg_message_id,
                username=r.from_username,
                reply_to_id=reply_to,
                reply_to_name=names.get(reply_to) if reply_to is not None else None,
                topic=labels[r.thread_id],
            )
        )
    return tuple(lines)
