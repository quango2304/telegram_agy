"""MCP server for ``agy``: send chat messages, persist per-chat memory, and
schedule tasks.

Which chat a call belongs to comes from the ``X-Chat-Key`` HTTP header, which the
agent service gives ``agy`` when it opens the chat's conversation. It is not a
tool argument, so the model never sees it and can't be talked into using another
one. Within the chat, messages only go to topics with an open run
(``reply_runs``): somewhere a person or a schedule is waiting for an answer.

SDK notes (mcp 2.1.1, verified against the installed package):
- ``FastMCP`` is now ``MCPServer`` (``from mcp.server import MCPServer``).
- ``streamable_http_app()`` already returns a Starlette app whose lifespan runs
  ``session_manager.run()``. We use that app directly instead of mounting it in
  an outer Starlette, which sidesteps the "Task group is not initialized" trap.
- ``TransportSecuritySettings`` is mandatory: DNS-rebinding protection is on by
  default and only accepts localhost, so a call from the ``worker`` container
  (Host: ``mcp:8000``) returns 421 unless ``mcp``/``mcp:*`` is allow-listed.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse
from telegram.error import TimedOut as TelegramTimedOut

from src.domain.entities.message import Message
from src.domain.entities.scheduled_task import ScheduledTask
from src.domain.interfaces.unit_of_work import IUnitOfWork
from src.infrastructure.agy.prompt_builder import topic_label
from src.infrastructure.config import get_settings
from src.infrastructure.db.engine import build_engine, build_session_factory
from src.infrastructure.db.uow import SqlAlchemyUnitOfWork
from src.infrastructure.schedule.cron import (
    ScheduleError,
    next_cron_run,
    parse_when,
    to_local_str,
    validate_cron,
)
from src.infrastructure.telegram.sender import TelegramSender
from src.shared.chunking import split_message
from src.shared.logger import get_logger
from src.shared.persona import BOT_LABEL, MEMORY_SOFT_LIMIT_CHARS

logger = get_logger(__name__)

mcp = MCPServer("memory")

# A turn may send at most this many messages per thing it has to answer
# (runaway-loop guard).
_MAX_MESSAGES_PER_RUN = 12


@dataclass(frozen=True)
class Target:
    """Where a send goes, and the run it counts for."""

    run_id: int
    thread_id: int
    chat_id: int
    topic_id: int
    reply_to: int | None


async def _chat_id(uow: IUnitOfWork, ctx: Context) -> int:
    key = (ctx.headers or {}).get("x-chat-key", "")
    session = await uow.sessions.get_by_key(key) if key else None
    if session is None:
        raise ToolError("Không xác định được nhóm chat.")
    return session.chat_id


async def _target(uow: IUnitOfWork, ctx: Context, topic_id: int, reply_to: int) -> Target:
    chat_id = await _chat_id(uow, ctx)
    runs = await uow.sessions.open_runs(chat_id)
    if not runs:
        raise ToolError("Không có tin nào đang chờ trả lời, đừng nhắn gì.")
    if sum(r.sent_count for r in runs) >= _MAX_MESSAGES_PER_RUN * len(runs):
        raise ToolError("Đã gửi quá nhiều tin trong lượt này, dừng lại.")
    topics = {r.topic_id for r in runs}
    if reply_to > 0:
        # The message replied to says which topic better than the model does.
        message = await uow.messages.find_in_chat(chat_id, reply_to)
        thread = await uow.threads.get_by_id(message.thread_id) if message else None
        if thread is not None and thread.topic_id in topics:
            topic_id = thread.topic_id
        elif thread is not None:
            reply_to = 0  # a message elsewhere can't be replied to from here
    if topic_id not in topics:
        raise ToolError(
            f"topic_id={topic_id} không có tin nào chờ trả lời. Dùng một trong: "
            + ", ".join(str(t) for t in sorted(topics))
        )
    here = [r for r in runs if r.topic_id == topic_id]
    run = next((r for r in here if r.trigger_tg_message_id == reply_to), here[-1])
    if reply_to <= 0 and not any(r.sent_count for r in here):
        # First message there: reply to what it answers, unless told otherwise.
        reply_to = run.trigger_tg_message_id or 0
    return Target(run.id, run.thread_id, chat_id, topic_id, reply_to or None)


_uow_factory: Callable[[], IUnitOfWork] | None = None
_sender: TelegramSender | None = None


def _uow() -> IUnitOfWork:
    # Built lazily so the async engine binds to uvicorn's running loop.
    global _uow_factory
    if _uow_factory is None:
        session_factory = build_session_factory(build_engine(get_settings().database_url))
        _uow_factory = lambda: SqlAlchemyUnitOfWork(session_factory)  # noqa: E731
    return _uow_factory()


def _telegram() -> TelegramSender:
    global _sender
    if _sender is None:
        _sender = TelegramSender(get_settings().telegram_bot_token)
    return _sender


@mcp.custom_route("/health", methods=["GET"])
async def health(_request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


@mcp.tool()
async def send_chat_message(
    ctx: Context, text: str, topic_id: int, reply_to_tg_message_id: int = 0
) -> str:
    """Gửi một tin nhắn vào nhóm / DM này.

    ĐÂY là cách duy nhất để nói với người dùng — chữ bạn viết ngoài tool không ai
    thấy. Gọi được nhiều lần trong một lượt để nhắn thành nhiều tin: ví dụ nhắn
    "chờ tao xíu" trước, làm xong rồi gọi lại để nhắn kết quả. Tin quá dài sẽ tự
    được cắt nhỏ.

    Args:
        text: nội dung tin nhắn.
        topic_id: topic của tin đang trả lời, ghi ở mục CẦN TRẢ LỜI (0 nếu nhóm
            không có topic).
        reply_to_tg_message_id: (tuỳ chọn) id tin nhắn Telegram cần reply vào —
            truyền id của tin người dùng bạn đang trả lời để tin của bạn gắn
            (reply) đúng vào tin đó. Bỏ trống nếu không cần reply ai cụ thể.
    """
    text = text.strip()
    if not text:
        raise ToolError("Tin nhắn rỗng.")

    async with _uow() as uow:
        to = await _target(uow, ctx, topic_id, reply_to_tg_message_id)

    chunks = split_message(text, get_settings().telegram_max_chars)
    sender = _telegram()
    sent: list[tuple[int, str]] = []
    unsent = ""
    for i, chunk in enumerate(chunks):
        try:
            sent_id = await sender.send_reply(
                to.chat_id, chunk, to.topic_id, to.reply_to if i == 0 else None
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "telegram send failed thread_id=%s part=%s err=%s", to.thread_id, i + 1, exc
            )
            if not sent:
                raise ToolError(f"Gửi Telegram lỗi: {exc}") from exc
            # Earlier parts are already in the chat: see the post-send rule below.
            unsent = chunk
            break
        sent.append((sent_id, chunk))

    # Everything past the actual send must be non-throwing: a raised error here
    # makes MCP report the tool as failed and agy re-sends.
    await _record_sent(to, sent, actions=len(sent))

    with contextlib.suppress(Exception):
        logger.info(
            "chat message sent thread_id=%s topic_id=%s parts=%s reply_to=%s ids=%s",
            to.thread_id,
            to.topic_id,
            len(sent),
            to.reply_to,
            [sent_id for sent_id, _ in sent],
        )
    ids = ", ".join(str(sent_id) for sent_id, _ in sent)
    if unsent:
        return (
            f"Chỉ gửi được {len(sent)}/{len(chunks)} phần (tg_message_id: {ids}). ĐỪNG gửi "
            "lại phần đã gửi. Muốn gửi nốt thì chỉ gửi từ đoạn bắt đầu bằng: "
            f"{unsent[:100]!r}"
        )
    return f"Đã gửi. tg_message_id: {ids}"


async def _record_sent(to: Target, sent: list[tuple[int, str]], *, actions: int) -> None:
    """Bookkeeping for something already in the chat. Never raises.

    The count commits on its own, first: the worker reads ``sent == 0`` as
    "nothing went out" and reruns the request, so it must not be lost just
    because storing the message failed."""
    try:
        async with _uow() as uow:
            await uow.sessions.bump_sent_count(to.run_id, actions)
            await uow.commit()
    except Exception:  # noqa: BLE001
        logger.exception("post-send count failed thread_id=%s", to.thread_id)
    try:
        async with _uow() as uow:
            for sent_id, text in sent:
                await uow.messages.add(
                    Message(
                        thread_id=to.thread_id,
                        tg_message_id=sent_id,
                        from_user_id=None,
                        from_username=None,
                        from_name=None,
                        is_bot_self=True,
                        in_session=True,  # the conversation wrote it
                        text=text,
                        sent_at=datetime.now(UTC),
                    )
                )
            await uow.commit()
    except Exception:  # noqa: BLE001
        logger.exception("post-send store failed thread_id=%s", to.thread_id)


@mcp.tool()
async def edit_chat_message(ctx: Context, tg_message_id: int, text: str) -> str:
    """Sửa lại một tin mà CHÍNH BẠN đã lỡ nhắn SAI.

    CHỈ dùng để đính chính: bạn nhắn ra rồi mới phát hiện sai số liệu, sai tên,
    nhầm người, sót ý quan trọng. KHÔNG dùng để thay tin báo "chờ tí" bằng kết
    quả — kết quả thì nhắn thành một tin mới. Chỉ sửa được tin của bot, trong
    đúng nhóm này.

    Args:
        tg_message_id: id tin nhắn cần sửa — chính là số `send_chat_message` trả về.
        text: nội dung mới (thay toàn bộ tin cũ).
    """
    text = text.strip()
    if not text:
        raise ToolError("Nội dung mới rỗng.")
    if len(text) > get_settings().telegram_max_chars:
        raise ToolError("Nội dung mới quá dài để sửa — gửi tin mới thay vì sửa.")

    async with _uow() as uow:
        chat_id = await _chat_id(uow, ctx)
        runs = await uow.sessions.open_runs(chat_id)
        # An edit loop is as spammy as a send loop; share the runaway budget.
        if not runs or sum(r.sent_count for r in runs) >= _MAX_MESSAGES_PER_RUN * len(runs):
            raise ToolError("Đã thao tác quá nhiều tin trong lượt này, dừng lại.")
        row = await uow.messages.find_in_chat(chat_id, tg_message_id)
        if row is None or not row.is_bot_self:
            raise ToolError(f"Không sửa được tin #{tg_message_id} — không phải tin của bot.")
        thread_id = row.thread_id
        run_id = next((r.id for r in runs if r.thread_id == thread_id), runs[-1].id)

    try:
        await _telegram().edit_text(chat_id, tg_message_id, text)
    except Exception as exc:  # noqa: BLE001
        logger.error("telegram edit failed", extra={"thread_id": thread_id, "err": str(exc)})
        raise ToolError(f"Sửa tin lỗi: {exc}") from exc

    # Post-send: the edit already landed in Telegram, so nothing below may raise.
    with contextlib.suppress(Exception):
        async with _uow() as uow:
            await uow.messages.update_text(thread_id, tg_message_id, text)
            await uow.sessions.bump_sent_count(run_id, 1)
            await uow.commit()
        logger.info("chat message edited thread_id=%s tg_message_id=%s", thread_id, tg_message_id)
    return "Đã sửa tin."


@mcp.tool()
async def search_history(ctx: Context, query: str, limit: int = 0) -> str:
    """Tìm lại tin nhắn CŨ của nhóm này, khi không còn thấy trong cuộc trò chuyện.

    Tìm theo từ khoá trên toàn bộ tin đã lưu của nhóm (mọi topic), trong khoảng
    thời gian còn giữ. Truyền vài từ khoá thôi, đừng truyền cả câu hỏi.

    Args:
        query: từ khoá cần tìm (vd "quán lẩu", "link figma").
        limit: (tuỳ chọn) số tin tối đa muốn lấy.
    """
    query = query.strip()
    if not query:
        raise ToolError("Thiếu từ khoá cần tìm.")
    settings = get_settings()
    capped = settings.history_search_limit
    n = capped if limit <= 0 else min(limit, capped)

    async with _uow() as uow:
        chat_id = await _chat_id(uow, ctx)
        rows = await uow.messages.search(chat_id, query, n)
        if not rows:
            return f'Không tìm thấy tin nào khớp "{query}".'
        topics = await _topic_labels(uow, chat_id)
        lines = [
            f"(id={r.tg_message_id}) [{to_local_str(r.sent_at)}] "
            f"[{topics[r.thread_id]}] "
            f"{BOT_LABEL if r.is_bot_self else (r.from_name or 'ai đó')}: "
            f"{r.text[:400]}"
            for r in rows
        ]
        return "\n".join(lines)


def _resolve_outbox_file(file_path: str, chat_outbox: str) -> Path:
    """Sync fs checks (kept out of the async tool body for ASYNC240). Returns the
    validated real path, or raises ToolError. This service can read every chat's
    outbox, so the path must be under the calling chat's own."""
    settings = get_settings()
    outbox = os.path.realpath(chat_outbox)
    real = os.path.realpath(file_path)
    if real == outbox or os.path.commonpath([real, outbox]) != outbox:
        raise ToolError(f"file_path phải nằm trong {chat_outbox}/.")
    if not os.path.isfile(real):
        raise ToolError(f"Không thấy file: {file_path}")
    size_mb = os.path.getsize(real) / (1024 * 1024)
    if size_mb > settings.telegram_max_file_mb:
        raise ToolError(
            f"File {size_mb:.1f}MB, quá {settings.telegram_max_file_mb}MB Telegram cho phép."
        )
    return Path(real)


def _safe_unlink(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink()


@mcp.tool()
async def send_chat_file(
    ctx: Context,
    file_path: str,
    topic_id: int,
    caption: str = "",
    reply_to_tg_message_id: int = 0,
) -> str:
    """Gửi một FILE vào nhóm / DM này.

    Trước đó hãy tải/ghi file cần gửi vào thư mục gửi file ghi trong hướng dẫn
    (ví dụ tải từ Google Drive bằng `composio` rồi lưu vào đó). Chỉ nhận đường
    dẫn tuyệt đối nằm trong thư mục đó. File sẽ bị xoá sau khi gửi xong.

    Args:
        file_path: đường dẫn tuyệt đối tới file.
        topic_id: topic của tin đang trả lời, như `send_chat_message`.
        caption: (tuỳ chọn) chú thích gửi kèm file.
        reply_to_tg_message_id: (tuỳ chọn) id tin nhắn Telegram cần reply vào —
            truyền id tin của người đã nhờ gửi file. Bỏ trống nếu không cần.
    """
    settings = get_settings()
    async with _uow() as uow:
        session = await uow.sessions.get_or_create(await _chat_id(uow, ctx))
        outbox = settings.chat_outbox(settings.chat_uid(session.id))
        to = await _target(uow, ctx, topic_id, reply_to_tg_message_id)
    path = _resolve_outbox_file(file_path, outbox)

    try:
        sent_id: int | None = await _telegram().send_file(
            to.chat_id, path, caption.strip(), to.topic_id, to.reply_to
        )
    except TelegramTimedOut:
        # The upload almost always completed; Telegram just didn't ACK in time.
        # Treat as delivered so agy doesn't retry and double-send.
        logger.warning("file send timed out (assumed delivered) thread_id=%s", to.thread_id)
        sent_id = None
    except Exception as exc:  # noqa: BLE001
        logger.error("telegram file send failed thread_id=%s err=%s", to.thread_id, exc)
        raise ToolError(f"Gửi file lỗi: {exc}") from exc

    # The file HAS been handed to Telegram. From here on nothing may raise: a
    # post-send error that surfaced as a tool failure would make agy retry and
    # send the file again (this is exactly how the 4x-send bug happened).
    label = f"[file: {path.name}]" + (f" {caption.strip()}" if caption.strip() else "")
    stored = [(sent_id, label)] if sent_id is not None else []
    await _record_sent(to, stored, actions=1)

    _safe_unlink(path)
    with contextlib.suppress(Exception):
        logger.info(
            "chat file sent thread_id=%s file_name=%s reply_to=%s",
            to.thread_id,
            path.name,
            to.reply_to,
        )
    return "Đã gửi file."


@mcp.tool()
async def update_memory(ctx: Context, memory: str) -> str:
    """Lưu ghi nhớ lâu dài cho cuộc trò chuyện hiện tại.

    Với chat riêng thì là ghi nhớ về người đó; với group/supergroup thì là MỘT
    ghi nhớ chung cho cả nhóm (dùng chung cho mọi topic trong nhóm). Gọi khi bạn
    biết được điều gì đáng nhớ (tên gọi, sở thích, cách xưng hô, quy ước riêng,
    việc đang làm...). Nội dung sẽ GHI ĐÈ toàn bộ ghi nhớ cũ, nên hãy gửi bản
    đầy đủ đã gộp.

    Ghi theo CÁCH GHI MEMORY trong hướng dẫn: mỗi người một dòng, lời dặn không
    kèm ngày, sự kiện thì có `[dd/mm/yyyy]` ở trước.

    Args:
        memory: toàn bộ nội dung ghi nhớ mới.
    """
    async with _uow() as uow:
        chat_id = await _chat_id(uow, ctx)
        stored = memory.strip()[:8000]
        await uow.memories.upsert(chat_id, stored)
        await uow.commit()
    # Saved: nothing below may raise (a raised error reads as a failed call).
    with contextlib.suppress(Exception):
        logger.info("memory updated chat_id=%s chars=%s", chat_id, len(stored))
    if len(stored) > MEMORY_SOFT_LIMIT_CHARS:
        # Said in the same turn, so the model can resend a tighter version now
        # instead of the next run paying for the bloat (and nudging) again.
        return (
            f"Đã lưu, nhưng ghi nhớ đang {len(stored)} ký tự, VƯỢT mức "
            f"{MEMORY_SOFT_LIMIT_CHARS}. Gọi lại `update_memory` ngay lượt này với bản "
            "gọn hơn: xoá sự kiện cũ, gộp ý trùng, giữ nguyên lời dặn."
        )
    return "Đã lưu ghi nhớ."


def _plan_run_at(when: str, cron: str) -> tuple[datetime, str | None]:
    """Return (first run_at UTC, cron-or-None). Exactly one of when/cron."""
    when, cron = when.strip(), cron.strip()
    if bool(when) == bool(cron):
        raise ToolError("Cần đúng một trong hai: 'when' (một lần) hoặc 'cron' (lặp lại).")
    try:
        if cron:
            cron = validate_cron(cron)
            return next_cron_run(cron), cron
        run_at = parse_when(when)
    except ScheduleError as exc:
        raise ToolError(str(exc)) from exc
    if run_at <= datetime.now(UTC):
        raise ToolError("Thời điểm 'when' đã ở quá khứ.")
    return run_at, None


async def _topic_labels(uow: IUnitOfWork, chat_id: int) -> dict[int, str]:
    threads = await uow.threads.list_for_chat(chat_id)
    return {t.id: topic_label(t.topic_id, t.topic_name) for t in threads}


def _fmt_task(t: ScheduledTask, topic: str) -> str:
    kind = f"lặp `{t.cron}`" if t.cron else "một lần"
    state = "" if t.enabled else " [đã tắt]"
    return (
        f"#{t.id} • {topic} • {kind}{state} • lần tới: {to_local_str(t.run_at)} • {t.instruction}"
    )


@mcp.tool()
async def schedule_task(
    ctx: Context,
    instruction: str,
    topic_id: int,
    when: str = "",
    cron: str = "",
    requested_by: str = "",
) -> str:
    """Hẹn cho nhóm này làm một việc vào lúc khác, hoặc lặp lại.

    Đến giờ, bot sẽ xử lý `instruction` y như vừa có người nhắn nó vào nhóm này
    (trong chính cuộc trò chuyện này). Dùng khi người ta nói kiểu "mỗi sáng
    9h nhắc cả nhóm họp", "5 phút nữa nhắc tao uống nước", "thứ 2 hàng tuần...".

    Args:
        instruction: việc cần làm, viết đầy đủ tự-chứa (vd "Nhắc cả nhóm họp
            standup lúc 9h").
        topic_id: topic sẽ nhắn kết quả vào — thường là topic của tin đang trả lời.
        when: thời điểm MỘT LẦN, ISO-8601 giờ Việt Nam (vd "2026-09-08T09:00").
        cron: biểu thức cron 5 trường cho việc LẶP LẠI, giờ Việt Nam
            (vd "0 9 * * *" = 9h sáng mỗi ngày; "*/30 * * * *" = mỗi 30 phút).
        requested_by: (tuỳ chọn) tên người yêu cầu, để bot xưng hô đúng khi tới giờ.
    """
    instruction = instruction.strip()
    if not instruction:
        raise ToolError("Thiếu 'instruction'.")
    run_at, cron_norm = _plan_run_at(when, cron)
    async with _uow() as uow:
        threads = await uow.threads.list_for_chat(await _chat_id(uow, ctx))
        thread = next((t for t in threads if t.topic_id == topic_id), None)
        if thread is None:
            raise ToolError(f"Nhóm này không có topic_id={topic_id}.")
        thread_id = thread.id
        label = topic_label(thread.topic_id, thread.topic_name)
        task = await uow.schedules.create(
            thread_id, instruction[:4000], run_at, cron_norm, (requested_by.strip() or None)
        )
        await uow.commit()
        summary = _fmt_task(task, label)
    # Committed: a raised error here would make agy schedule it twice.
    with contextlib.suppress(Exception):
        logger.info("task scheduled thread_id=%s run_at=%s", thread_id, run_at.isoformat())
    return f"Đã đặt lịch. {summary}"


@mcp.tool()
async def list_scheduled_tasks(ctx: Context) -> str:
    """Liệt kê các việc đã hẹn giờ của cả nhóm, mọi topic (kèm id để sửa/xoá)."""
    async with _uow() as uow:
        chat_id = await _chat_id(uow, ctx)
        topics = await _topic_labels(uow, chat_id)
        tasks = await uow.schedules.list_for_chat(chat_id)
        lines = [_fmt_task(t, topics[t.thread_id]) for t in tasks]
    if not lines:
        return "Nhóm này chưa hẹn việc gì."
    return "\n".join(lines)


@mcp.tool()
async def update_scheduled_task(
    ctx: Context,
    task_id: int,
    instruction: str = "",
    when: str = "",
    cron: str = "",
    enabled: bool | None = None,
) -> str:
    """Sửa một việc đã hẹn (theo id lấy từ list_scheduled_tasks).

    Chỉ truyền trường muốn đổi. Đổi `when` hoặc `cron` sẽ tính lại giờ chạy kế.
    `enabled=false` để tạm dừng, `true` để bật lại.
    """
    fields: dict[str, object] = {}
    if instruction.strip():
        fields["instruction"] = instruction.strip()[:4000]
    if when.strip() or cron.strip():
        run_at, cron_norm = _plan_run_at(when, cron)
        fields["run_at"] = run_at
        fields["cron"] = cron_norm  # None => switch to one-off
    if enabled is not None:
        fields["enabled"] = enabled
    if not fields:
        raise ToolError("Không có gì để sửa.")

    async with _uow() as uow:
        chat_id = await _chat_id(uow, ctx)
        existing = await uow.schedules.get_for_chat(chat_id, task_id)
        if existing is None:
            raise ToolError(f"Không tìm thấy việc #{task_id} trong nhóm này.")
        await uow.schedules.update_fields(task_id, **fields)
        await uow.commit()
        topics = await _topic_labels(uow, chat_id)
        updated = await uow.schedules.get_for_chat(chat_id, task_id)
        summary = _fmt_task(updated, topics[updated.thread_id]) if updated else ""
    return f"Đã cập nhật. {summary}"


@mcp.tool()
async def cancel_scheduled_task(ctx: Context, task_id: int) -> str:
    """Xoá hẳn một việc đã hẹn (theo id lấy từ list_scheduled_tasks)."""
    async with _uow() as uow:
        task = await uow.schedules.get_for_chat(await _chat_id(uow, ctx), task_id)
        if task is None:
            raise ToolError(f"Không tìm thấy việc #{task_id} trong nhóm này.")
        await uow.schedules.delete(task_id)
        await uow.commit()
    return f"Đã xoá việc #{task_id}."


_security = TransportSecuritySettings(
    allowed_hosts=[
        "mcp",
        "mcp:*",
        "mcp:8000",
        "localhost",
        "localhost:*",
        "127.0.0.1",
        "127.0.0.1:*",
    ],
    allowed_origins=["http://mcp:*", "http://localhost:*", "http://127.0.0.1:*"],
)

app = mcp.streamable_http_app(streamable_http_path="/mcp", transport_security=_security)
