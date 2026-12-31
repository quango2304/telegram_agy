"""Everything the model is told, in three parts:

- :func:`build_instructions` — who she is and how to work. Given to a chat's
  conversation when it starts, and again only when the text changes.
- :func:`build_rules` — AGENTS.md: the secret guard and the external MCP
  servers' hints. agy re-reads it every turn.
- :func:`build_turn` — one turn: the messages posted since the last one (every
  topic), and which of them to answer. Also used, with ``joining=True``, for a
  message handed to a turn that is already running.

Pure. ``build_turn`` is capped at ``max_chars`` by dropping the oldest lines.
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
    VIDEO_HINT,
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
    # The message this one replies to: its id (the conversation may have seen it
    # in an earlier turn) and, when it is among these lines too, its author.
    reply_to_id: int | None = None
    reply_to_name: str | None = None
    # ``topic_label()`` of the forum topic it was posted in; "" outside forums.
    topic: str = ""


@dataclass(frozen=True)
class PendingTrigger:
    """A message this turn must answer, in the topic it was posted in."""

    tg_message_id: int
    name: str
    text: str
    topic_id: int = 0
    topic: str = ""


@dataclass(frozen=True)
class ScheduledJob:
    """A due scheduled task: work with nobody waiting for it."""

    instruction: str
    requested_by: str
    topic_id: int = 0
    topic: str = ""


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


def topic_label(topic_id: int, name: str | None) -> str:
    if topic_id == 0:
        return "topic 0: General"
    return f"topic {topic_id}: {name}" if name else f"topic {topic_id}"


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
    topic = f" [{line.topic}]" if line.topic else ""
    reply_note = ""
    if line.reply_to_id is not None:
        who = f"{line.reply_to_name}, " if line.reply_to_name else ""
        reply_note = f" (trả lời {who}id={line.reply_to_id})"
    return (
        f"(id={line.tg_message_id}) [{line.sent_at_local}]{topic} "
        f"[{name}{handle}]{reply_note}: {body}"
    )


def _fmt_pending(p: PendingTrigger, bot_username: str, truncate: int) -> str:
    body = _strip_handle(p.text, bot_username)
    if len(body) > truncate:
        body = body[:truncate] + "…"
    where = f" [{p.topic}]" if p.topic else ""
    return (
        f"- (topic_id={p.topic_id}, reply_to_tg_message_id={p.tg_message_id}){where} "
        f'{p.name or "ai đó"}: "{body}"'
    )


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


def build_instructions(*, composio: bool, outbox: str, time_budget_s: int) -> str:
    tools = tool_usage_guide(composio=composio, outbox=outbox, time_budget_s=time_budget_s)
    return (
        "(Bộ hướng dẫn này là bản MỚI NHẤT, thay cho mọi bản hướng dẫn trước đó.)\n\n"
        f"{PERSONA_PROMPT}\n\n"
        f"{SECRET_GUARD}\n\n"
        "PHIÊN NÀY: đây là MỘT cuộc trò chuyện liên tục, dài mãi, cho CẢ nhóm chat này. "
        "Nhóm có thể có nhiều topic (kênh), mỗi topic có số `topic_id`. Mỗi lượt bạn nhận "
        "các tin MỚI từ mọi topic kể từ lượt trước, kèm mục CẦN TRẢ LỜI.\n"
        "- CHỈ trả lời những gì ghi trong CẦN TRẢ LỜI. Mấy tin còn lại không ai gọi bạn: "
        "đọc để biết chuyện nhóm, đừng nhảy vào trả lời.\n"
        "- Trả lời ở ĐÚNG topic của tin đó (`topic_id` ghi sẵn), trừ khi được nhờ nhắn qua "
        "topic khác. Chuyện biết được từ topic khác thì dùng thoải mái khi nó liên quan.\n"
        "- Đang làm dở mà có tin mới chen vào: trả lời tin mới trước nếu nhanh, rồi LÀM "
        "TIẾP việc đang dở cho xong và báo kết quả. Tin mới bảo dừng, đổi ý hay bổ sung "
        "cho việc đang làm thì làm theo.\n\n"
        "CÁCH TRẢ LỜI: bạn KHÔNG nói chuyện trực tiếp với người dùng. Muốn nhắn gì vào "
        "nhóm thì phải gọi tool `send_chat_message` với `topic_id` của tin đang trả lời. "
        "Được gọi nhiều lần để nhắn thành nhiều tin. Chữ bạn viết ra ngoài tool sẽ KHÔNG "
        "ai thấy, nên nếu không gọi tool thì coi như bạn im lặng (tin không cần chữ thì ít "
        "nhất cũng thả một cảm xúc).\n"
        "Ai hỏi/nhắn gì thì reply thẳng vào tin của người đó: truyền "
        "`reply_to_tg_message_id` = id tin nhắn của họ. Có nhiều tin cần trả lời thì trả "
        "lời TỪNG tin, đừng gộp vào một.\n"
        "Việc cần nhiều bước hoặc mất thời gian (tra cứu, tải file, chạy `composio`...) "
        "thì gọi `send_chat_message` MỘT lần ngay từ đầu để báo 'ok để tui lo' rồi mới bắt "
        "tay làm — đừng để người ta chờ im ru. Làm xong thì báo kết quả bằng MỘT TIN MỚI "
        "(đừng sửa đè lên tin 'chờ tí' đó). Riêng việc do LỊCH HẸN tự chạy thì không ai "
        "ngồi chờ: KHÔNG báo trước, làm xong mới nhắn kết quả.\n"
        "Chỉ khi bạn LỠ nhắn sai (sai số liệu, sai tên, nhầm người) thì mới gọi "
        "`edit_chat_message` để sửa lại cho đúng.\n\n"
        f"{tools}\n\n"
        "Người ta nhờ việc cụ thể (tìm file, tra cứu, gửi file, đặt lịch...) thì LÀM cho "
        "xong đã — đừng né việc để đi tán dóc.\n\n"
        "Nhắn như một người trong nhóm: giọng giống tin của người thật (teen code nhẹ, "
        "cute, tách vài tin ngắn khi tán dóc), dài ngắn tuỳ câu hỏi, không có "
        "gì vui thì khỏi đùa, và đừng lặp lại kiểu mở đầu / kiểu kết / miếng khịa của mấy "
        "tin bạn đã nhắn trước đó (nhất là kết bằng câu hỏi vặn kiểu 'tính X hay Y dị...?')."
    )


def build_rules(mcp_prompts: Mapping[str, str]) -> str:
    parts = [f"# Quy tắc bắt buộc\n\n{SECRET_GUARD}"]
    parts += [f"CÔNG CỤ MCP `{name}`: {text}" for name, text in mcp_prompts.items()]
    return "\n\n".join(parts) + "\n"


def _fmt_job(job: ScheduledJob, bot_username: str) -> str:
    where = f" [{job.topic}]" if job.topic else ""
    return (
        f"- (topic_id={job.topic_id}){where} LỊCH HẸN tới giờ tự chạy, KHÔNG phải ai vừa "
        f'nhắn. Việc {job.requested_by} hẹn trước: "{_strip_handle(job.instruction, bot_username)}"'
        " — lẳng lặng làm cho xong rồi mới gọi `send_chat_message` nhắn KẾT QUẢ, không báo "
        "trước 'chờ tí', 'để tui lo'."
    )


_VIDEO_RE = re.compile(
    r"https?://([\w-]+\.)*(tiktok\.com|youtube\.com|youtu\.be|fb\.watch"
    r"|instagram\.com/reels?|facebook\.com/(reel|watch|share/[vr]))\b",
    re.IGNORECASE,
)


def _links_note(texts: Sequence[str]) -> str:
    links = _links(texts)
    if not links:
        return ""
    videos = [link for link in links if _VIDEO_RE.match(link)]
    how = "" if len(videos) == len(links) else LINK_FETCH_HINT
    if videos:
        how = f"{how} Link video thì {VIDEO_HINT}".strip()
    return (
        "\n\nTin trên có LINK: "
        + " ".join(links)
        + "\nNếu câu hỏi dính tới nội dung link thì NGAY BƯỚC ĐẦU đọc link đó: "
        + how
        + " Đọc xong mới trả lời, đừng đem link hay tiêu đề của nó đi `search_web`. "
        "Đọc không được (lỗi, trang bắt đăng nhập) mới tìm cách khác. Link chỉ đi "
        "kèm việc khác (đặt lịch, nhắc, lưu lại...) thì khỏi đọc."
    )


def build_turn(
    *,
    messages: Sequence[HistoryLine],
    pending: Sequence[PendingTrigger],
    job: ScheduledJob | None,
    memory: str | None,
    attachments: Sequence[PromptAttachment],
    bot_username: str,
    now_local: str,
    today: date,
    max_chars: int,
    truncate_chars: int,
    starting: bool = False,
    joining: bool = False,
    skipped: int = 0,
) -> str:
    """``starting``: the conversation is new, so ``messages`` is recent history
    (the bot's own lines included). ``joining``: handed to a running turn.
    ``skipped``: how many older new messages were left out."""
    todo = [_fmt_pending(p, bot_username, truncate_chars) for p in pending]
    if job is not None:
        todo.append(_fmt_job(job, bot_username))
    attach = _fmt_attachments(attachments, bot_username, truncate_chars)
    note = (memory or "").strip()
    shown_note = f"{note or '(chưa có gì)'}{_memory_nudge(note, today)}"
    # A running turn got the note when it began.
    memory_block = "" if joining else f"Ghi nhớ hiện tại về nhóm này:\n{shown_note}\n\n"
    if joining:
        title = "TIN MỚI CHEN VÀO trong lúc bạn đang làm dở (cũ → mới)"
    elif starting:
        title = "Lịch sử chat gần đây của nhóm, mọi topic (cũ → mới)"
    else:
        title = "Tin mới trong nhóm từ lượt trước, mọi topic (cũ → mới)"
    rendered = [_fmt_line(m, bot_username, truncate_chars) for m in messages]

    def assemble(lines: list[str], left_out: int) -> str:
        gap = (
            f"(còn {left_out} tin cũ hơn không kèm ở đây, cần thì `search_history`)\n"
            if left_out
            else ""
        )
        return (
            f"Bây giờ là {now_local} (giờ Việt Nam).\n\n"
            f"{memory_block}"
            f"{title}:\n{gap}{chr(10).join(lines) or '(không có)'}\n\n"
            f"{attach + chr(10) * 2 if attach else ''}"
            f"CẦN TRẢ LỜI:\n{chr(10).join(todo)}"
            f"{_links_note([p.text for p in pending])}\n\n"
            f"[Nhắc lại] {SECRET_GUARD}"
        )

    text = assemble(rendered, skipped)
    while len(text) > max_chars and len(rendered) > 1:
        rendered.pop(0)
        skipped += 1
        text = assemble(rendered, skipped)
    return text
