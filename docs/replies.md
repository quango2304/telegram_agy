# Replies: triggers, the conversation, acknowledgement

## When the bot answers

Trigger detection is pure (`src/delivery/telegram/triggers.py`). The bot answers
when:

- the chat is **private**, or
- the message **@-mentions** the bot (text mention counts), or
- the message **replies to one of the bot's own messages**.

It never answers another bot (two bots in a group must not lock into an infinite
exchange), an edited message, or a service message.

> A **sticker cannot carry a mention**, so in a group a sticker-only message only
> triggers when it replies to one of the bot's messages (in a private chat it
> always does). When it does trigger, the bot actually looks at the sticker —
> see [media.md](media.md).

> **Group setup:** make the bot an admin, or disable privacy mode in BotFather.
> A non-admin bot with default privacy only *receives* messages that mention or
> reply to it, so stored history would be full of holes.

Every message the bot can see is stored regardless of whether it triggers a reply.

## One conversation per chat

A whole group, with all its topics, is **one `agy` conversation that never ends**.
It is not rebuilt per reply: each turn only adds what is new.

1. `bot` stores every message, and marks the ones asking for a reply
   (`messages.is_trigger`). Only those enqueue a task.
2. The worker claims **every message of the chat, from any topic, that the
   conversation has not seen yet** (`messages.in_session`) and hands them over in
   one turn, each labelled with its topic, plus a `CẦN TRẢ LỜI` list naming the
   triggers. Untagged chatter is read, never answered.
3. `agy` calls **`send_chat_message`** with the topic of the message it answers,
   once or several times ("chờ tí… xong rồi, đây"). The `mcp` service does the
   sending and stores each message as `is_bot_self`.

So a question tagged in *General* can be answered with something said in *Ebooks*
an hour ago, and lands in *General*.

`in_session` is a flag per row and not a "last id seen" mark, because rows commit
out of order and a mark would skip one for good.

A new conversation starts with the chat's newest `SESSION_CATCHUP_LIMIT` (200)
messages, the bot's own included. The same number caps one hand-over after a long
quiet period; the turn says how many older ones were left out.

### What the model is told

| Text | When | Built by |
|---|---|---|
| Persona, `SECRET_GUARD`, how to work, tool guide | when the conversation starts, and again when the text changes | `build_instructions` |
| `AGENTS.md`: `SECRET_GUARD`, external servers' hints | rewritten every turn, re-read by `agy` every turn | `build_rules` |
| Time, chat memory, new messages, attachments, what to answer | every turn | `build_turn` |

- `chat_sessions.prompt_hash` records which version of the instructions a
  conversation has. After a deploy that changes them, each chat's next turn
  resumes with the new text. `agy` **appends** it and never replaces the old one,
  so the text opens by saying it supersedes all earlier versions.
- `agy` cuts `AGENTS.md` at about 24,000 bytes. Keep it short. Chat memory
  deliberately stays out of it: members influence that text, and `AGENTS.md` counts
  as hard rules.

### Messages that arrive while it is working

Nobody queues behind a slow job. A new trigger **joins the running turn**
(`/steer`), whatever topic it is in: `agy` reads it after its current step, and a
shell command that is still running moves to the background. It answers the new
message, then goes on with the first job and reports it. If the new message says
stop or changes the request, it does that instead.

Measured: a question asked 14s into a 36s shell command was answered 5s later, and
the command's result still arrived. "Thôi dừng đi" stopped a `sleep 40` in 6s.

Each joining message gets a full `AGY_TIMEOUT_SECONDS` again, up to twice that for
the whole turn. If the turn ends at that very moment, the hand-over is refused and
the message starts a turn of its own.

Two Redis locks per chat keep this in order: `lock:turn:<chat>` is held by the task
that started the turn (60s TTL with a heartbeat, so a killed worker frees the chat
within a minute), `lock:handover:<chat>` while messages are collected and handed
over.

Several people tagging at once end up in one turn (at most `_MAX_PENDING`, 10), one
answer each, in the right topic. The other tasks then log `trigger already handed
over`.

A runaway guard caps a turn at **12 visible actions** (messages, edits, reactions,
stickers, polls…) **per thing to answer**.

### Long conversations: compaction

When the context reaches `AGY_COMPACT_TOKENS` (100,000), the agent sends `/compact`
**after** the reply, while nobody is waiting. It takes 5–10s. The instructions and
the recent part survive, older parts become a summary. Facts that must last go into
chat memory ([memory-and-history.md](memory-and-history.md)).

**Why not leave it to `agy`'s own auto-compaction?** It runs before the model has
read the new prompt, and summarises that away with the rest. In testing (2026-12-31)
the bot then answered an older "chào Đần" a second time and never answered the
actual question. It stays on as a backstop at 4× our limit, for a single turn that
grows huge by itself.

### A conversation that is lost or broken

If `agy` can't read a conversation, or every turn in it fails on its own context,
the agent reports `session_lost`. The worker starts a new conversation from the
stored messages and answers in the same go. Without this the chat would stay silent
for good, since every later turn fails the same way. This was seen with an
auto-compaction limit of 30K, where the compaction itself failed
(`maxMessageTokens must be positive`). `agy` reports such errors as the model's
*text* (`⚠ agent executor error: …`) and ends the turn normally, so the agent looks
for that text.

### Forgetting to report

Text the model writes outside a tool reaches nobody. On 2026-12-31 it said "để em
soi kỹ lại", ran four searches, wrote a complete answer as plain text and ended the
turn. To the worker that looked fine, because one message had been sent.

So the agent keeps track of whether anything was sent **after** the last piece of
work. If a turn ends with work unreported, or with nothing sent at all, it asks
once, inside the same turn, for the missing answer (`agent turn reminded to report`
in the log). The reminder lets the model stay silent when it already said
everything or means to, for example a schedule that only reports when something
happens. A reaction counts as an answer only when no work was done ("cảm ơn nha").

**The cause was Helium, not our wording.** The model does mean to call the
tool. Now and then the call comes out malformed and `agy` passes it on as plain text.
Some of these texts still end in the rest of the call
(`…nha sếp,toolSummary:Send Tiki rumor fact-check,topic_id:2}`). Most have no such
trace, so for those this is the likely explanation, not a proven one. It happens on
the long answer after a lookup, not in short chat.

Measured on 2026-12-31 (`agy` 1.6.6, real prompts and tools, Telegram faked), as turns
that ended with the answer unsent before the reminder:

| Tried | Unsent |
|---|---|
| **Hydrogen medium, new / real conversation** (the default) | **0 of 32 / 0 of 48** |
| Hydrogen high, new / real conversation | 0 of 32 / 0 of 48 |
| Hydrogen low, new conversation | 0 of 32 |
| Helium high, new conversation | 6 of 64 |
| Helium high, copy of a real group's conversation | 30 of 168 |
| Helium low / medium, new conversation | 8 of 32 / 7 of 32 |
| Helium xhigh, new / real conversation | 0 of 32 / 5 of 48, about 7s slower per turn |
| No "để em xem" message first, real conversation | 6 of 12 |
| Explaining that the group is outside and the tool is the only way out | 4 of 24 |
| The same, injected by an `agy` hook right after every lookup | 8 of 24 |
| Compacting the conversation after such a turn | no lasting effect (7 of 44) |

So changing the model was the fix, and more or louder instructions were not; don't
add them again without measuring. Before changing `AGY_MODEL`, measure this first, with
at least 40 turns per version: with 12, the unchanged bot scored anything from 0 to 4.

The reminder stays as the safety net. On Helium, all 96 turns measured with it got
their answer, for about 6s on the turns that needed it.

## Silence is deliberate

If a turn fails, times out, or never calls a send tool, **the thread stays silent**.
There is no fallback message. This is a chosen trade-off: no fake reassurance. The
only signal is the reaction, which flips from 👀 to 😴 (`REACTION_FAILED`). The log
says which case it was — see [operations.md](operations.md#why-didnt-the-bot-answer).

What happens to the messages of a failed turn:

- **Something was sent, or the turn timed out or was cut off:** they count as
  handed over. The conversation knows about them, and the next turn often finishes
  the job by itself: after a timeout on "tóm tắt 5 tin công nghệ", a later "còn sống
  không" got its answer *and* the five stories.
- **Nothing was sent and the turn never really ran** (quota, upstream error, failed
  start): they go back, and the next turn in the chat picks them up.
- **The agent is restarting:** the task retries every 3s until it is back.

An upstream blip (`UNAVAILABLE`, 5xx, 429) with nothing sent yet is retried once
after 5s. Nothing is retried after a send, because that would repeat it.

### Messages sent during a restart

`bot` keeps Telegram's pending updates (`drop_pending_updates=False`), so what
people post during a deploy is stored and can still trigger a reply. Telegram
holds updates for up to 24 hours. A backlog older than the cutoff below is stored
but not answered.

### Stale triggers are dropped

A trigger that went back waits for the next turn, which can be the next day. On
2026-11-19 a question bác Hiệp asked at 14:32 the afternoon before was batched into
a reply to Toản's message, and the answer landed under Toản's message. Toản: "reply
của bác Hiệp giờ nó mới tl".

So a trigger older than `TRIGGER_MAX_AGE_MINUTES` (default 30) is still read, but
not listed under `CẦN TRẢ LỜI`, and logged as `stale triggers skipped …
tg_ids=[…]`. The 😴 on it stays as the trace. The cutoff is floored at
`reply_timeout_max` + 300s, the longest a live trigger can wait.

## Acknowledgement: the 👀 and 😴 reactions

When a message is handed to `agy`, the bot reacts with `REACTION_ACK` (default 👀) on
it, and **clears it once the turn is over** and its topic got an answer.

`agy` can also react itself (`react_to_message`), and for a "cảm ơn nha" that is the
whole answer. A bot has one reaction per message, so its own takes the place of the
👀. `reply_runs.reacted` records that, otherwise clearing the 👀 at the end would
remove it.

If the run fails (an error, a timeout, or no send tool called, whether or not a
"chờ tí" went out first), the 👀 is **replaced** by `REACTION_FAILED` (default
😴). That reaction is the only trace that the bot saw the message at all, since a
failed run leaves the thread silent. A bare 👀 used to stay instead, and it reads
as "still working" forever. The group took it for "hết token rồi hả".
A bot can hold one reaction per message, so setting 😴 replaces the 👀.
Telegram's bot reaction list has 😴 but no 💤. Set `REACTION_FAILED=` (empty) to
keep the 👀.

Setting the reaction is best-effort: a group can restrict `available_reactions`,
and that must never fail a reply. Set `REACTION_ACK=` (empty) to disable.

A 👀 that never goes away means the worker was killed mid-turn. The answer may still
have come: the agent finishes the turn without it.

### "typing…"

While the turn runs, the worker sends `sendChatAction(typing)` every 4s to each
topic with an open run, because Telegram drops it after 5s or when a message from
the bot arrives. Topics that join mid-turn are included.

Telegram has a real "Thinking…" and streaming display (`sendMessageDraft`), but only
in **private chats**; there is no equivalent in a group (Bot API 10.5, checked
2026-12-31). We don't use it: a person doesn't show their thinking either.

## Editing — for corrections only

`send_chat_message` returns the Telegram message ids it sent, so `agy` can call
**`edit_chat_message`** on one of its own messages afterwards.

This is **only** for setting the record straight: it said something wrong — a bad
number, the wrong name, the wrong person — and wants to fix it in place rather than
leave the mistake sitting in the chat.

It is deliberately **not** used to collapse the "chờ tí" placeholder into the
answer. A long-running turn triggered by a message sends the placeholder and then
a **separate** message with the result, so the chat keeps the natural shape of
someone saying "hang on" and then coming back. The prompt says this explicitly;
if you loosen that wording, expect the model to start editing placeholders again.

A **scheduled** run skips the placeholder entirely — nobody is waiting on a timer
— see [scheduled-tasks.md](scheduled-tasks.md).

Only the bot's own messages in this chat can be edited. Edits share the runaway
budget with sends.
