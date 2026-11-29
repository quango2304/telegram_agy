# Memory, history and search

Three different mechanisms, often confused. They are deliberately decoupled.

| Mechanism | Scope | Lifetime |
|---|---|---|
| Prompt window (`CONTEXT_MESSAGE_LIMIT`, default 30) | per thread | the newest N messages, rebuilt every run |
| Retention (`MESSAGE_RETENTION_DAYS`, default 10) | per thread | how long a row survives in the database |
| Chat memory (`update_memory`) | per **chat** | until overwritten — never auto-deleted |

## The prompt window

Every run loads the newest `CONTEXT_MESSAGE_LIMIT` messages for the thread,
oldest → newest, and renders them as
`(id=tg_message_id) [time] [name (@username)] (trả lời X): text` lines:

- `id` is the Telegram message id, on **every** line, not just the one named in
  the closing instruction — `agy` can `reply_to_tg_message_id` onto any message
  in the window, e.g. "reply to what Khoa said earlier", not only the newest
  trigger.
- `(@username)` shows only when Telegram gave that sender a username, and never
  for the bot's own lines.
- the local timestamp (`sent_at`, Asia/Ho_Chi_Minh) always shows.
- the "trả lời X" part only appears when the message was a Telegram reply to
  another message that is *itself inside this same fetched window* (resolved by
  `tg_message_id`, not a separate DB lookup) — a reply to something older that
  already scrolled out is rendered with no reply note, rather than guessed at.

The whole prompt is one argv string, so it is capped at `AGY_PROMPT_MAX_CHARS`:
oldest history lines are dropped first, then the memory block is truncated.

Individual messages longer than `AGY_MESSAGE_TRUNCATE_CHARS` are cut with an
ellipsis.

## Retention

An hourly job deletes messages older than `MESSAGE_RETENTION_DAYS` — **except**
each thread's newest `CONTEXT_MESSAGE_LIMIT` rows, which are kept regardless of
age. A thread nobody has posted in for weeks still has context to answer with.

It is one `DELETE … USING` with a window function covering every thread at once —
do not loop in Python. `chat_threads` and `chat_memories` are never touched.

## Searching older messages

Between the prompt window and the retention cutoff sit messages that have scrolled
out of context but are still in the database. The **`search_history`** MCP tool
reaches them: `agy` calls it with keywords when someone asks about something older
("hôm trước ai gửi cái link đó").

- Searches the whole **chat** — every forum topic of a group — matching how memory
  is scoped.
- Backed by a Postgres `tsvector` **generated column** with the `simple`
  configuration, plus a GIN index. The two-argument `to_tsvector` is the IMMUTABLE
  form a generated column requires.
- Falls back to `ILIKE` when the tokeniser finds nothing (a fragment inside a
  longer word, odd punctuation).
- Capped at `HISTORY_SEARCH_LIMIT` (default 20) rows per call, so a broad keyword
  cannot flood the agent's context.

**Known limit:** `simple` does no stemming and no accent folding, so `ca phe` will
not match `cà phê`.

## Chat memory

`update_memory` stores one long-lived note per **chat** — one row for a private
chat, one shared across every forum topic of a group. It is the only recall that
survives retention indefinitely.

The tool **overwrites**; it does not append. The prompt tells `agy` to send the
full merged note (current memory + the new fact), because sending only the new
part would wipe everything else.

The prompt also tells the model, using the real `CONTEXT_MESSAGE_LIMIT` value,
that it only ever sees the last N messages — that is *why* writing to memory in
the same turn matters, rather than "later".

The prompt also says memory is for *understanding* people, not a joke bank: a
fact in it should not be dragged into replies on unrelated topics. Without that,
one salty line (someone's losing stock) became the punchline of every reply in
the chat — see [model-routing.md](model-routing.md#persona-across-models).

### Format: dated events, undated rules

The prompt's `CÁCH GHI MEMORY` block sets one shape for every note:

```
- Giọng nhóm: …
- Tuan Ba (@Tuanzba, "cụ Bá"): thích ĐTCL, Fable; [27/11/2026] mới bị kick khỏi cty, đang tìm việc
- Bác Hiệp (@hieph): phải gọi là "bác Hiệp"
- Nhóm: [29/11/2026] sharing Vibe Stack 20h30
```

- **One line per person**, with short items separated by `;`. A `- Nhóm:` line
  holds anything that belongs to the whole chat.
- **Standing facts and requests** carry no date: how to address someone, bans,
  tastes, job. They stay until they stop being true, and a cleanup must keep
  them at full strength.
- **Events** carry `[dd/mm/yyyy]` right before the item: when it happened, or
  when it will happen. This covers news about someone, a kèo, a plan, or work in
  progress.

Events older than `MEMORY_EVENT_TTL_DAYS` (14, `src/shared/persona.py`) are
deleted. One that still matters long-term ("đổi công ty") is rewritten as a
standing fact without its date. A kèo past its date goes, and is not turned into
"hay rủ…". The point of the date is that cleanup has something to go on. An
undated "Nhóm đang rủ đi đánh cầu lông" sat in prod memory for weeks and came
back as an invented kèo.

Two code-side checks back the prompt up:

- `build_prompt` adds a nudge under the memory block when the note is over 3000
  characters **or** holds a dated event past the TTL. The nudge names the
  expired tags, e.g. `có sự kiện đã quá 14 ngày ([02/11/2026], …)`. The date
  scan is `expired_memory_events` in `prompt_builder.py`. It is pure, and it
  ignores malformed dates rather than guessing. A tidy note gets no nudge and
  costs no extra tool call.
- `update_memory` still saves an over-budget note, but its reply says
  `Đã lưu, nhưng ghi nhớ đang N ký tự, VƯỢT mức 3000…`. The model can then
  resend a tighter version in the same turn.

Tested on Hydrogen with the prod note:

- A new "mới bị kick rồi ae" was stored as `[27/11/2026] …`, and the existing
  events gained dates.
- Three planted events from early November were deleted, and one from five days
  earlier was kept.
- In both runs every standing instruction survived word for word.

### The `Giọng nhóm` line

The first line of each chat's memory is `- Giọng nhóm: …` — one or two sentences
(under `STYLE_LINE_MAX_CHARS` = 200, `src/shared/persona.py`) on how that chat
talks: how people address each other, abbreviations and slang they use, how they
laugh, short or long messages. The persona tells the model to speak like that, so
the bot blends into each group instead of having one voice everywhere.

- The model writes it itself via `update_memory`. If the line is missing and the
  window already has a fair number of human messages, it adds it in that turn —
  the first reply in a chat after the change may make one extra tool call.
- It is built from **human** lines only, never `[Gen Đần]` lines; copying the
  bot's own lines would just lock in whatever voice it already had.
- It is kept short because it shares the 3000-character soft budget with the
  facts about members, and the busiest prod group was already at ~2500.
- Style requests a person made for themselves ("gọi tao là chúa công") stay in
  their own memory line and win over this chat-wide default.

### Keeping it small

The prompt sets a **soft budget of 3000 characters**
(`MEMORY_SOFT_LIMIT_CHARS` in `src/shared/persona.py`) and instructs the model to
curate: merge duplicates, summarise, drop what is stale or no longer true. A note
that grows unbounded is paid for in input tokens on *every single reply* and
eventually becomes an unreadable pile.

The MCP tool still hard-caps at **8000** characters as a backstop, but that is a
truncation, not a plan — if notes routinely hit it, the curation instruction is
not working and should be tightened.

The instruction alone did not hold. By 2026-11-27 the prod group's note was at
3167 characters, full of finished events (World Championship scores, a sharing
session held on 01/11, a cancelled kèo). One stale line, "Nhóm đang rủ đi đánh
cầu lông ở trường Trương Quyền", turned into an invented "tối nay 19h30 kèo cầu
lông trường Trương Quyền" when Toản said "m lên kèo luôn đi". Two changes
followed:

- The memory rules now say to delete dated events (kèo, lịch hẹn, sharing,
  tournament results) once their date has passed, and to drop old
  "đang rủ / đang tính" lines.
- When the stored note is **over** the soft budget, `build_prompt` adds a line
  under it: "(Ghi nhớ đang N ký tự, VƯỢT mức 3000 — lượt này gọi
  `update_memory` gửi bản đã dọn gọn…)". That run then rewrites it.

A rewrite can also lose things. In an early test, the model turned the
badminton line into "hay rủ đánh cầu lông" instead of deleting it, and softened
"nghiêm cấm cà khịa sếp" into a list of banned topics. So both the rule and the
nudge now say: delete past events outright, don't rephrase them, and keep every
standing instruction (address forms, bans, personal requests) at full strength.
With that wording, Hydrogen rewrites of the prod note came out at about 1900
characters, with the badminton line gone and the Toản ban kept word for word.

> Changing the soft budget is a prompt change: re-test that the model still
> merges rather than replaces, since those two behaviours are easy to confuse.
