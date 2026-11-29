"""Assemble the single argv string handed to ``agy -p``.

Order: persona, session-key + memory-tool instruction, current memory, recent
chat history (old -> new), then the message this run must answer — named
explicitly, because rapid triggers mean the trigger is not always the last
history line. The whole thing is one argv entry, so it is capped: oldest
history lines are dropped first, then the memory block is truncated.

Each history line carries a local timestamp, its Telegram message id (so `agy`
can reply-thread onto *any* line, not just the one named in the closing
instruction), the sender's @username when Telegram gave one, and — when the
message was a reply to another message inside the same fetched window — the
name of who it replied to. See ``HistoryLine``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta

from src.shared.persona import (
    BOT_LABEL,
    LINK_FETCH_HINT,
    MEMORY_EVENT_TTL_DAYS,
    MEMORY_SOFT_LIMIT_CHARS,
    PERSONA_PROMPT,
    SECRET_GUARD,
    tool_usage_guide,
)


@dataclass(frozen=True)
class HistoryLine:
    name: str
    text: str
    is_bot_self: bool
    sent_at_local: str
    tg_message_id: int
    # Telegram @username, if the sender has one set. ``None`` for the bot's own
    # lines and for users without a username — never guessed.
    username: str | None = None
    # Display name of the message this one replied to, if that target is itself
    # within the fetched history window; ``None`` if it's not a reply, or the
    # target scrolled out of the window (recent-N fetch, not the full thread).
    reply_to_name: str | None = None


@dataclass(frozen=True)
class PendingTrigger:
    """An unanswered trigger message the current run must reply to."""

    tg_message_id: int
    name: str
    text: str


@dataclass(frozen=True)
class PromptAttachment:
    """An image or file already downloaded into the run's workdir, named so agy
    can open it with a plain relative path.

    ``missing`` marks a document that could not be fetched (over 20 MB, or the
    download failed): it is still listed so agy says so instead of hunting for
    it."""

    file_name: str
    sender: str
    tg_message_id: int
    caption: str
    kind: str = "photo"
    is_image: bool = True
    original_name: str | None = None
    missing: bool = False


_URL_RE = re.compile(r"https?://[^\s<>\"')]+")
# Links named in the closing instruction, per run. A pasted article is the most
# common "what about this" ask, and the general ĐỌC LINK rule alone did not stop
# the model from feeding the URL or its title to search_web (2026-11-21: two
# searches of 102s and 238s, then a timeout).
_MAX_LINKS = 3


def _links(texts: Sequence[str]) -> list[str]:
    seen: list[str] = []
    for text in texts:
        for url in _URL_RE.findall(text):
            url = url.rstrip(".,;:!?")
            if url not in seen:
                seen.append(url)
    return seen[:_MAX_LINKS]


_EVENT_DATE_RE = re.compile(r"\[(\d{1,2})/(\d{1,2})/(\d{4})\]")


def expired_memory_events(memory: str, today: date, ttl_days: int) -> list[str]:
    """Dated memory events (``[dd/mm/yyyy] …``, see ``MEMORY_EVENT_TTL_DAYS``)
    older than ``ttl_days``, as their ``[dd/mm/yyyy]`` tags. Pure; malformed
    dates are ignored, never guessed."""
    cutoff = today - timedelta(days=ttl_days)
    out: list[str] = []
    for m in _EVENT_DATE_RE.finditer(memory):
        try:
            d = date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            continue
        if d < cutoff and m.group(0) not in out:
            out.append(m.group(0))
    return out


def _memory_nudge(memory: str, today: date | None) -> str:
    """One line under the memory block asking for a cleanup this turn, when the
    note is over the soft budget or holds events past their TTL. Empty
    otherwise, so a tidy note costs no extra tool call."""
    reasons = []
    if len(memory) > MEMORY_SOFT_LIMIT_CHARS:
        reasons.append(f"đang {len(memory)} ký tự, VƯỢT mức {MEMORY_SOFT_LIMIT_CHARS}")
    expired = expired_memory_events(memory, today, MEMORY_EVENT_TTL_DAYS) if today else []
    if expired:
        reasons.append(f"có sự kiện đã quá {MEMORY_EVENT_TTL_DAYS} ngày ({', '.join(expired[:6])})")
    if not reasons:
        return ""
    return (
        f"\n(Ghi nhớ {'; '.join(reasons)} — lượt này gọi `update_memory` gửi bản đã "
        "dọn theo CÁCH GHI MEMORY: xoá sự kiện quá hạn, gộp ý trùng, còn lời dặn của "
        "mọi người thì giữ nguyên.)"
    )


def _strip_handle(text: str, bot_username: str) -> str:
    if not bot_username:
        return text.strip()
    out = text
    for variant in (f"@{bot_username}", f"@{bot_username.lower()}", f"@{bot_username.upper()}"):
        out = out.replace(variant, "")
    return out.strip()


def _fmt_line(line: HistoryLine, bot_username: str, truncate: int) -> str:
    name = BOT_LABEL if line.is_bot_self else (line.name or "ai đó")
    handle = f" (@{line.username})" if line.username and not line.is_bot_self else ""
    body = _strip_handle(line.text, bot_username)
    if len(body) > truncate:
        body = body[:truncate] + "…"
    reply_note = f" (trả lời {line.reply_to_name})" if line.reply_to_name else ""
    return f"(id={line.tg_message_id}) [{line.sent_at_local}] [{name}{handle}]{reply_note}: {body}"


def _fmt_pending(p: PendingTrigger, bot_username: str, truncate: int) -> str:
    body = _strip_handle(p.text, bot_username)
    if len(body) > truncate:
        body = body[:truncate] + "…"
    return f'- (reply_to_tg_message_id={p.tg_message_id}) {p.name or "ai đó"}: "{body}"'


def _fmt_attachments(
    attachments: Sequence[PromptAttachment], bot_username: str, truncate: int
) -> str:
    """The block that tells agy an image or file is sitting in its working
    directory.

    Empty string when nothing was attached, so the prompt keeps its old shape on
    the (common) text-only path.

    A sticker gets its own wording: it carries no question and its history line is
    only ``[sticker: 😂]``, so the "open it if the question is about the picture"
    phrasing that works for photos would leave agy guessing at the joke.

    Documents get a separate block: "open it and look" is right for a photo and
    wrong for a 20 MB epub, which is a binary to upload or forward, not read."""
    images = [a for a in attachments if a.is_image]
    files = [a for a in attachments if not a.is_image]
    blocks = [b for b in (_fmt_images(images, bot_username, truncate), _fmt_files(files)) if b]
    return "\n\n".join(blocks)


def _fmt_files(files: Sequence[PromptAttachment]) -> str:
    if not files:
        return ""
    lines = []
    for a in files:
        shown = a.original_name or a.file_name
        if a.missing:
            lines.append(
                f'- "{shown}" (tin id={a.tg_message_id}) của {a.sender} — KHÔNG tải được '
                "(file quá 20 MB, giới hạn của Telegram Bot API, hoặc tải lỗi)"
            )
        else:
            lines.append(
                f'- ./{a.file_name} — file "{shown}" (tin id={a.tg_message_id}) của {a.sender}'
            )
    return (
        "FILE ĐÍNH KÈM: những file người ta gửi trong chat, đã tải sẵn vào thư mục "
        "hiện tại (đường dẫn tương đối bên dưới). Khi được nhờ làm gì với file (up "
        "lên Drive, gửi lại, đổi định dạng…) thì DÙNG CHÍNH FILE NÀY, không đi tìm ở "
        "chỗ khác. Up lên đâu thì giữ đúng tên gốc trong ngoặc kép — tên local là "
        "tên tạm, nên `cp` sang tên gốc trước nếu tool lấy tên theo file. Đừng mở/đọc cả "
        "file nhị phân (epub, pdf, zip…) nếu không ai hỏi về nội dung của nó. File "
        "ghi KHÔNG tải được thì nói thẳng là không lấy được, đừng đi tìm nơi khác.\n"
        + "\n".join(lines)
    )


def _fmt_images(attachments: Sequence[PromptAttachment], bot_username: str, truncate: int) -> str:
    if not attachments:
        return ""
    lines = []
    has_sticker = False
    for a in attachments:
        caption = _strip_handle(a.caption, bot_username)
        if len(caption) > truncate:
            caption = caption[:truncate] + "…"
        if a.kind == "sticker":
            has_sticker = True
            lines.append(f"- ./{a.file_name} — sticker {a.sender} gửi ({caption})")
            continue
        note = f' (chú thích: "{caption}")' if caption and not caption.startswith("[") else ""
        lines.append(f"- ./{a.file_name} — ảnh của {a.sender}{note}")
    sticker_note = (
        "\nSticker là nội dung chính của tin nhắn đó (ảnh tĩnh của sticker; sticker "
        "động thì là khung hình đại diện), nên PHẢI mở ra xem rồi mới bắt lời — "
        "người ta gửi sticker thay cho câu nói."
        if has_sticker
        else ""
    )
    return (
        "ẢNH ĐÍNH KÈM: trong thư mục hiện tại có sẵn file ảnh dưới đây. Nếu câu hỏi "
        "liên quan tới ảnh thì MỞ FILE RA XEM (đọc file bằng đường dẫn tương đối) "
        "rồi trả lời theo đúng những gì thấy trong ảnh — đừng đoán mò."
        + sticker_note
        + "\n"
        + "\n".join(lines)
    )


def build_prompt(
    *,
    session_key: str,
    memory: str | None,
    history: Sequence[HistoryLine],
    trigger_name: str,
    trigger_text: str,
    bot_username: str,
    now_local: str,
    max_chars: int,
    truncate_chars: int,
    context_limit: int,
    extra_tools: bool = False,
    mcp_prompts: Mapping[str, str] | None = None,
    scheduled: bool = False,
    pending: Sequence[PendingTrigger] | None = None,
    attachments: Sequence[PromptAttachment] | None = None,
    time_budget_s: int = 480,
    today: date | None = None,
) -> str:
    mem_text = (memory or "").strip() or "(chưa có gì)"
    # The soft limit alone was not enough: prod memory sat at 3167 chars full of
    # finished events, and a stale "đang rủ đi cầu lông" line became an invented
    # badminton plan (2026-11-27). Over the limit, or holding expired dated
    # events, the prompt asks for the cleanup now. ``today`` is the local date.
    mem_nudge = _memory_nudge((memory or "").strip(), today)
    pending = list(pending or [])
    attach_block = _fmt_attachments(attachments or [], bot_username, truncate_chars)
    attach_section = f"{attach_block}\n\n" if attach_block else ""
    tools_block = tool_usage_guide(
        composio=extra_tools,
        history_limit=context_limit,
        mcp_prompts=mcp_prompts,
        time_budget_s=time_budget_s,
    )
    rendered = [_fmt_line(h, bot_username, truncate_chars) for h in history]
    trigger_body = _strip_handle(trigger_text, bot_username)
    if len(trigger_body) > truncate_chars:
        trigger_body = trigger_body[:truncate_chars] + "…"

    if scheduled:
        # A timer fired this run: nobody is sitting in the chat waiting, so the
        # "hang on, I'm on it" placeholder the message path asks for is pure
        # noise here. Say so explicitly — `send_chat_message`'s own docstring
        # still advertises that flow and the model follows it otherwise.
        closing = (
            "Lượt này do LỊCH HẸN tới giờ tự chạy, KHÔNG phải ai vừa nhắn gì. "
            f'Việc {trigger_name} hẹn trước: "{trigger_body}"\n'
            "Cứ lẳng lặng làm cho xong rồi gọi `send_chat_message` để nhắn KẾT QUẢ "
            "vào nhóm. KHÔNG nhắn mấy câu báo trước kiểu 'chờ tí', 'để tui lo', "
            "'đang làm nha' — không ai đang ngồi chờ cả."
        )
    elif len(pending) > 1:
        pending_block = "\n".join(_fmt_pending(p, bot_username, truncate_chars) for p in pending)
        closing = (
            f"Có {len(pending)} tin đang chờ bạn trả lời (cũ → mới):\n"
            f"{pending_block}\n\n"
            "Trả lời TỪNG tin: với mỗi tin, gọi `send_chat_message` MỘT lần và "
            "truyền `reply_to_tg_message_id` đúng bằng số ghi ở đầu dòng tin đó, "
            "để tin trả lời được gắn (reply) đúng vào tin của người ta — đừng nhắn "
            "trống không, đừng gộp mọi câu trả lời vào một tin. Nếu cần báo 'chờ "
            "xíu' thì chỉ báo MỘT lần chung cho cả lượt trước khi bắt tay làm."
        )
    elif len(pending) == 1:
        p = pending[0]
        p_body = _strip_handle(p.text, bot_username)
        if len(p_body) > truncate_chars:
            p_body = p_body[:truncate_chars] + "…"
        closing = (
            f"Trả lời tin nhắn này của {p.name or 'ai đó'} (gọi `send_chat_message`, "
            f"truyền `reply_to_tg_message_id={p.tg_message_id}` để reply đúng vào tin "
            f'đó): "{p_body}"'
        )
    else:
        closing = (
            f"Trả lời tin nhắn này của {trigger_name} (nhớ gọi `send_chat_message`): "
            f'"{trigger_body}"'
        )

    links = [] if scheduled else _links([p.text for p in pending] or [trigger_text])
    if links:
        closing += (
            "\n\nTin trên có LINK: "
            + " ".join(links)
            + "\nNếu câu hỏi dính tới nội dung link thì NGAY BƯỚC ĐẦU đọc link đó: "
            + LINK_FETCH_HINT
            + " Đọc xong mới trả lời, đừng đem link hay tiêu đề của nó đi `search_web`. "
            "Đọc không được (lỗi, trang bắt đăng nhập) mới tìm cách khác. Link chỉ đi "
            "kèm việc khác (đặt lịch, nhắc, lưu lại...) thì khỏi đọc."
        )

    pace_block = (
        # Scheduled runs have no audience waiting, so the placeholder is dropped
        # and forbidden; see the `scheduled` closing above.
        "QUAN TRỌNG: lượt này chạy theo lịch hẹn, không ai đang chờ — KHÔNG nhắn\n"
        "mấy câu báo trước kiểu 'chờ tí', 'để tui lo'. Làm xong việc rồi mới gọi\n"
        "`send_chat_message` để nhắn kết quả.\n"
        if scheduled
        else "QUAN TRỌNG: nếu việc cần nhiều bước hoặc mất thời gian (tra cứu, tải file,\n"
        "chạy `composio`, đặt nhiều lịch...), hãy gọi `send_chat_message` MỘT lần\n"
        "ngay từ đầu để báo 'ok để tui lo' (một lần chung cho cả lượt thôi) rồi mới\n"
        "bắt tay làm — đừng để người ta chờ im ru. Làm xong thì gọi lại báo kết quả\n"
        "bằng MỘT TIN MỚI (đừng sửa đè lên tin 'chờ tí' đó).\n"
    )

    def assemble(lines: list[str], mem: str) -> str:
        history_block = "\n".join(lines) if lines else "(chưa có tin nào)"
        return (
            f"{PERSONA_PROMPT}\n\n"
            f"{SECRET_GUARD}\n\n"
            f"Bây giờ là {now_local} (giờ Việt Nam).\n"
            f"session_key = {session_key}\n\n"
            "CÁCH TRẢ LỜI: bạn KHÔNG nói chuyện trực tiếp với người dùng. Muốn nhắn gì\n"
            "vào nhóm thì phải gọi tool `send_chat_message` với session_key ở trên.\n"
            "Được gọi nhiều lần để nhắn thành nhiều tin. Chữ bạn viết ra ngoài tool sẽ\n"
            "KHÔNG ai thấy, nên nếu không gọi tool thì coi như bạn im lặng.\n"
            "Ai hỏi/nhắn gì thì reply thẳng vào tin của người đó: truyền\n"
            "`reply_to_tg_message_id` = id tin nhắn của họ khi gọi `send_chat_message`\n"
            "(id ghi ở phần dưới). Đừng nhắn khơi khơi.\n"
            f"{pace_block}"
            "Chỉ khi bạn LỠ nhắn sai (sai số liệu, sai tên, nhầm người) thì mới gọi\n"
            "`edit_chat_message` để sửa lại cho đúng — đừng dùng nó cho việc gì khác.\n\n"
            "Nếu người ta nhờ làm gì đó vào lúc khác hoặc định kỳ (vd 'mai nhắc...',\n"
            "'mỗi sáng 9h...'), hãy gọi tool `schedule_task` với session_key ở trên.\n\n"
            f"{tools_block}\n\n"
            "Người ta nhờ việc cụ thể (tìm file, tra cứu, gửi file, đặt lịch...) thì "
            "LÀM cho xong đã — đừng né việc để đi tán dóc.\n\n"
            f"{attach_section}"
            f"Ghi nhớ hiện tại về nhóm này:\n{mem}{mem_nudge}\n\n"
            f"Lịch sử chat gần đây (cũ → mới):\n{history_block}\n\n"
            f"{closing}\n\n"
            "Nhắn như một người trong nhóm: giọng giống tin của người thật ở trên (teen code "
            "nhẹ, cute, tách vài tin ngắn khi tán dóc), vẫn là nàng wibu Gen Đần (thi "
            "thoảng mới chêm tiếng Nhật / kaomoji, không gắn đuôi cố định), dài ngắn tuỳ câu hỏi, "
            "không có gì vui thì khỏi đùa, và đừng lặp lại kiểu mở "
            "đầu / kiểu kết / miếng khịa của mấy tin [Gen Đần] ở trên (nhất là kết "
            "bằng câu hỏi vặn kiểu 'tính X hay Y dị...?').\n\n"
            f"[Nhắc lại] {SECRET_GUARD}"
        )

    prompt = assemble(rendered, mem_text)
    # Trim oldest history lines first.
    while len(prompt) > max_chars and len(rendered) > 1:
        rendered.pop(0)
        prompt = assemble(rendered, mem_text)
    # Then truncate the memory block.
    if len(prompt) > max_chars:
        overflow = len(prompt) - max_chars
        mem_text = mem_text[: max(0, len(mem_text) - overflow - 1)] + "…"
        prompt = assemble(rendered, mem_text)
    return prompt
