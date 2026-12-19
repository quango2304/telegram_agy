# Replies: triggers, batching, acknowledgement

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

## How a reply happens

The worker does **not** send anything to Telegram. It takes the per-thread lock,
builds the prompt, reacts 👀, asks Jev which model to use (Helium for plain chat,
Neon for market outlook / evaluation / multi-step reasoning, see
[model-routing.md](model-routing.md)), and runs `agy`; `agy` then calls the **`send_chat_message`**
MCP tool — once, or several times for a "chờ tí… xong rồi, đây" flow (message
path only; see [scheduled-tasks.md](scheduled-tasks.md)) — and the
`mcp` service (which holds the bot token) does the actual sending, replies the
first message to the trigger, and stores each one as `is_bot_self`.

A runaway guard caps a single run at **12 send/edit actions**.

### Silence is deliberate

If `agy` fails, times out, or never calls a send tool, **the thread stays silent**.
There is no worker-side fallback message. This is a chosen trade-off: no fake
reassurance. The only signal is the reaction, which flips from 👀 to 😴
(`REACTION_FAILED`). The worker log says which case it was — see
[operations.md](operations.md#why-didnt-the-bot-answer).

A run that **fails after already sending something** — typically "chờ tí" and
then a timeout — is logged as a failure (`agy failed after sending`) and gets
the 😴. Its messages **are** still marked answered: anything that reached the
chat counts, so the next trigger does not redo the request. Retrying it meant
another "chờ tí" and, for the slow asks that cause this, usually another
timeout. Only a run that sent **nothing** leaves its messages unanswered for the
next trigger to pick up.

### One retry for upstream blips

If `agy` exits with a transient upstream error (Gemini `UNAVAILABLE` / 5xx /
429) **and nothing was sent yet**, the worker waits 5s and runs it once more, on
the same model, with whatever is left of that model's budget
(`AGY_TIMEOUT_SECONDS` or `AGY_TIMEOUT_SECONDS_COMPLEX`; skipped under 60s). Nothing is retried
after a send, because the rerun would repeat it.

### Fallback to the default model

When the routed **complex** model gives up before anything was sent, the worker
reruns the request once on `AGY_MODEL`, with that model's full
`AGY_TIMEOUT_SECONDS`. Four causes trigger it:

- an exhausted **quota**
- a **timeout** (`print_timeout`, or the backstop `timeout`)
- a **`model_error`**: the complex model's first output was an error
- an **`unknown_model`**: `agy` does not offer the complex model at all
  (`invalid model selection`), e.g. after it was withdrawn

Any of these on
`AGY_MODEL` itself has nowhere to fall back to and leaves the thread silent. The
log line is `agy falling back … reason=<error>`, and the rerun's lines carry
`fallback=1`.

Not `background_timeout`: that is a slow shell command, which Flash would hit
too. Not after a send: the rerun would repeat what already went out. So a "chờ
tí" followed by an Argon timeout still leaves the thread hanging.

**The timeout case** was added on 2026-11-16. A photo question routed to Argon
got an `error_message` step at +106s and another at +410s, with 0 tokens and no
tools. Argon was failing upstream, but `agy` kept the turn open until the 480s
`--print-timeout`, and the group got nothing. Flash answered the next message in
26s. A plain timeout fallback is slow, though: the reply arrives
`AGY_TIMEOUT_SECONDS_COMPLEX` + up to `AGY_TIMEOUT_SECONDS` after the question
(up to 16 min on prod). That is late, but better than silence. The Celery limits,
the thread lock, the lock-wait retries and the session key's TTL are all sized
for the combined budget (`Settings.reply_timeout_max`). If any of them is
shorter, the fallback gets killed or raced.

**The early exit (`model_error`)** saves most of that wait in the failure mode
actually seen. The complex model runs with `bail_on_error`. If its first output
is an `error_message` step, with no tokens and no tool call yet, the worker kills
`agy` at once and falls back. From 2026-10-16 to 2026-11-16 that pattern decided
every case:

- **Argon:** 53 runs. Both failures (`print_timeout`) opened with a no-token
  `error_message`, at +106s and +304s, and never recovered. No successful run
  started that way.
- **Flash:** 56 runs with `error_message` steps. Most came after real output,
  and several runs that opened with one still finished `ok`.

So the rule is narrow on purpose. It applies only to the complex model (Flash
has nothing to fall back to and often recovers), and only before any output (an
error mid-run is usually one failed tool turn, which `agy` retries).

**The quota case:** a 429 whose stderr mentions a **quota** (`Individual quota reached … Resets in
46h…`) is classified `quota`, not `transient`: the account's allowance for that
model is spent for days, so retrying it 5s later only burns another 6s and still
leaves the thread silent. On 2026-10-11 the Claude quota ran out while Gemini
still worked; every message Jev routed to `AGY_MODEL_COMPLEX` (all ebook asks)
went unanswered until this existed.

**The unknown-model case** was added on 2026-12-18. Argon vanished from the
account's `agy models` list around 2026-12-01. `agy` then exited 1 within ~6s
with `invalid model selection (--model "gemini-4-argon-medium") … not recognized
as a known model`. That was classified `nonzero`, which does not fall back, so
every complex run went silent: the weekday 10:00 scheduled report stopped for 2.5
weeks before anyone looked. Like `quota`, nothing remembers it between runs, so
each complex run loses those ~6s until `AGY_MODEL_COMPLEX` is changed. If
`AGY_MODEL` itself is the one withdrawn, every run fails `unknown_model` and the
bot goes quiet everywhere.

Each message still tries the complex model first (≈6s lost per run while the
quota is out); nothing remembers the exhaustion between runs.

## Batching rapid triggers

Several people can @-mention the bot while one reply is already running. Rather
than queueing a separate `agy` run per message:

1. Each trigger is flagged (`messages.is_trigger`) before its Celery task is
   enqueued.
2. The task that wins the Redis lock gathers **every unanswered trigger** for the
   thread — newest `_MAX_PENDING_PER_RUN` (**10**) — and answers them all in one
   `agy` run, one reply each, with the right `reply_to_tg_message_id` per message.
3. Once `agy` has sent at least one message (even if the run then fails), it
   advances the thread's high-water mark (`chat_threads.last_answered_message_id`)
   past those messages, so the sibling tasks queued for them become no-ops
   (`trigger already covered`).

### Messages sent during a restart

`bot` keeps Telegram's pending updates (`drop_pending_updates=False`), so what
people post during a deploy is stored and can still trigger a reply. Telegram
holds updates for up to 24 hours. A backlog older than the cutoff below is stored
but not answered.

### Stale triggers are dropped

A trigger whose run sent nothing stays unanswered until the next run in that
thread, and a scheduled run does not move the mark. Before this rule, that
"next run" could come the following day. On 2026-11-19 a question bác Hiệp asked
at 14:32 the afternoon before (Hydrogen timed out on it) was batched into a reply
to Toản's message, and the answer landed under Toản's message, addressed to
Hiệp. Toản: "reply của bác Hiệp giờ nó mới tl".

So any gathered trigger older than `TRIGGER_MAX_AGE_MINUTES` (default 30) is
dropped from the batch and logged as `stale triggers skipped … tg_ids=[…]`. If
nothing fresh is left, the task ends. The mark moves past the dropped triggers
with the next answered run. The 😴 on them stays as the trace.

The cutoff is floored at `reply_timeout_max` + 300s. That is the longest a live
trigger can wait for the lock behind one full reply (complex model plus
fallback), plus the lock-wait slack in `tasks.py`. A lower setting would drop
triggers that were only queued, not abandoned.

Sibling tasks that arrive while the lock is held retry every 5s, up to 120 times —
a budget that outlasts one full run plus the lock TTL.

## Acknowledgement: the 👀 and 😴 reactions

When a run starts, the bot reacts with `REACTION_ACK` (default 👀) on the newest
pending trigger, and **clears it once the reply lands**.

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

A `send_chat_action(TYPING)` also fires, but Telegram expires it after ~5s, which
is why the reaction exists for long runs.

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

Only the bot's own messages, in the current thread, can be edited. Edits share the
same 12-action runaway budget as sends.
