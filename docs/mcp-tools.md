# MCP tools

`agy` cannot talk to the user directly. Text it writes outside a tool call is seen
by nobody — the only way to reach the chat is the MCP server this project hosts
(`src/delivery/mcp/server.py`, server name **`memory`**).

## Which chat a call belongs to

The agent opens each chat's conversation with an **`X-Chat-Key`** HTTP header for
this server (`chat_sessions.mcp_key`, random, one per chat). Every tool reads the
chat from it. It is not a tool argument: the model never sees it, so no injected
instruction can make the bot post into, read or remember for another chat.

Inside the chat, a message goes to a topic with an **open run**, that is where a
person or a schedule is waiting for an answer in this turn. Any other topic of the
chat needs an explicit `other_topic=true`; without it the tool answers with the
list of valid topics. The model mixes topic ids up now and then, so writing
somewhere nobody asked has to be a decision and not a slip. With no open run at
all, nothing can be sent. When `reply_to_tg_message_id` names a
message of such a topic, that topic wins over `topic_id`, because the model
occasionally mixes them up.

Everything visible in the chat (messages, edits, deletions, reactions, stickers,
polls) shares one budget per turn, `_MAX_MESSAGES_PER_RUN`.

The server is reachable only on the compose network. Never publish port 8010
anywhere but local dev.

## Tools

| Tool | What it does |
|---|---|
| `send_chat_message(text, topic_id, reply_to_tg_message_id=0)` | Send a message to a topic being answered, or to another one with `other_topic=true` (stickers, polls and files take it too). Callable several times per turn. The first one in a topic replies to the trigger by default. Long text is auto-chunked. Returns the Telegram message ids it sent. |
| `react_to_message(tg_message_id, emoji)` | React to someone's message; an empty `emoji` removes it. Only the emoji Telegram allows bots (73). On the message being answered it replaces the 👀, see [replies.md](replies.md#acknowledgement-the--and--reactions). |
| `send_chat_sticker(emoji, topic_id, set_name="", …)` | Send a sticker picked by its emoji. Sets: see below. |
| `list_stickers()` | The sets it can use here, and which emoji people here send most. |
| `send_chat_poll(question, options, topic_id, multiple=False, anonymous=False)` | Create a poll, 2–12 options. |
| `close_chat_poll(tg_message_id)` | Close one of its polls and return the votes. Telegram gives a bot the count only on closing or through poll updates, which we don't store. |
| `list_topics()` | Every topic seen in the chat, with its id and name. |
| `delete_chat_message(tg_message_id)` | Delete one of its own messages (sent twice, wrong topic). Telegram allows it for 48 hours. |
| `edit_chat_message(tg_message_id, text)` | Correct a message the bot itself already sent in this chat (wrong number, wrong name). **Not** for turning a "chờ tí" placeholder into the answer — that is a new message. |
| `send_chat_file(file_path, topic_id, caption="", reply_to_tg_message_id=0)` | Send a file. jpg/png/webp, gif and mp4 show in the chat as a picture, GIF or video; when Telegram refuses one as a picture, or with `as_document=true`, it goes as a plain file. Paths must be under the chat's own `/outbox/<uid>`; files over `TELEGRAM_MAX_FILE_MB` (50) are rejected; the file is deleted after sending. |
| `update_memory(memory)` | Overwrite the per-chat long-term note. Send the full merged text — it replaces, never appends. Soft budget 3000 chars (prompt), hard cap 8000 (tool). Over 3000 it still saves, but replies "Đã lưu, nhưng … VƯỢT mức 3000…" so the model can resend a tighter version that turn. Format (one line per person, `[dd/mm/yyyy]` on events only): [memory-and-history.md](memory-and-history.md#format-dated-events-undated-rules). |
| `search_history(query, limit=0)` | Keyword-search older messages of this chat, every topic, with the topic named. |
| `schedule_task(instruction, topic_id, when="", cron="", requested_by="")` | Schedule a one-off or recurring task whose result goes to a topic. |
| `list_scheduled_tasks()` | List the whole chat's scheduled tasks with ids and topics. |
| `update_scheduled_task(task_id, …)` | Edit instruction, timing, or enabled state. |
| `cancel_scheduled_task(task_id)` | Delete a scheduled task. |

## Stickers

A bot can send any sticker of a public set. The sets on offer in a chat are the
ones people there have sent, most used first, read from the stored messages
(`[sticker: 😂 — bộ "Name"]`), then those in `STICKER_SETS`. So a set becomes
available as soon as someone sends one sticker from it, and drops out when message
retention has removed them all. Within a set the tool picks a random sticker with
the asked emoji.

## The post-send rule

**Anything that runs after a tool has already had an external effect must not
raise.** MCP reports a raised exception as a failed tool call, and `agy` retries —
re-sending a message or a file that already went out.

This bit us once for real: a `logger.info(..., extra={"name": ...})` used `name`,
a reserved `LogRecord` field, so the *success* log threw after the file was sent
and `agy` sent it up to four times. Post-effect code is wrapped in
`contextlib.suppress(Exception)` for this reason. Keep it that way.

The send count is committed before the message is stored, in its own
transaction. The worker reads a count of 0 as "nothing went out" and may redo
the turn, so a failed message insert must not take the count with it.

The same applies to a long text sent in several parts. If a later part fails,
`send_chat_message` does not raise: it reports how many parts landed and where
the unsent text starts, so `agy` does not repeat the earlier ones.

## Other servers

These are the tools of our own `memory` server. Extra servers (local `npx` / `uvx`
commands or remote URLs) can be added without code: see
[external-mcp-servers.md](external-mcp-servers.md).
