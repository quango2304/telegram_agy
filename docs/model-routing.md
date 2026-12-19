# Model routing

Every `agy` run picks one of two models first:

| | Model (default) | Budget | For |
|---|---|---|---|
| simple | `AGY_MODEL` = `gemini-helium-high` | `AGY_TIMEOUT_SECONDS` = 300s | casual chat, quick Q&A, lookups, translation, reminders |
| complex | `AGY_MODEL_COMPLEX` = `gemini-4-neon-medium` | `AGY_TIMEOUT_SECONDS_COMPLEX` = 480s | market outlook, evaluation / valuation, comparisons, multi-step reasoning, finding / downloading / sending a book or file |

The complex model was `claude-sonnet-5-5-high` until 2026-10-14, when `agy`
added Gemini 4 Argon (`agy models`: `gemini-4-argon-low|medium|high`). `-medium`
was chosen over `-high` for speed and quota; Gemini 3.1 Pro, the old code
default, is no longer offered.

The complex model was `gemini-4-argon-medium` until 2026-12-18. Argon
disappeared from `agy models` around 2026-12-01, with no changelog entry (agy
1.5.18). Every run Jev routed to it exited at once with `invalid model selection
… is not recognized as a known model`. That error was classified `nonzero`, which
does not fall back, so those threads stayed silent for 2.5 weeks. The weekday
10:00 gold / VN-Index report was the one people noticed. Now that error is
`unknown_model` and falls back to `AGY_MODEL` (step 6 below). Neon
(`gemini-4-neon-low|medium|high|xhigh`, added in agy 1.5.12) replaced it. `-medium`
keeps the level Argon ran at. A one-line Vietnamese question took ~7.5s. Notes
below that say "Argon" record what Argon did; they were not re-measured on Neon.

**When a model vanishes, check `agy models`** as the `agy` user in the worker:
`docker compose -f docker-compose.yml exec -u agy worker agy models`. The list is
per account and can change without an `agy` upgrade.

The simple model was `gemini-4-hydrogen-high` until 2026-12-19, when it moved to
Gemini Helium (`agy models`: `gemini-helium-low|medium|high|xhigh`, no `4` in the
name). `-high` keeps the effort level Hydrogen ran at. Notes below that say
"Hydrogen" record what Hydrogen did; they were not re-measured on Helium.

Before that it was `gemini-3.8-flash-high` until 2026-11-18, when it moved to
Gemini 4 Hydrogen (`agy models`: `gemini-4-hydrogen-low|medium|high|xhigh`).
`-high` keeps the effort level Flash ran at. On a one-line Vietnamese question
it took ~10s against Flash's ~8s. Notes below that say "Flash" record what
Flash did; they were not re-measured on Hydrogen.

Book and file asks are deliberately **complex** (added 2026-10-11). They are
multi-tool jobs: Composio Drive search, then download, then `send_chat_file`, or
the slow `search_ebooks` tool ([external-mcp-servers.md](external-mcp-servers.md)).
Before this, Jev read "có sách Sapiens không" as a quick lookup (`p_complex=0.00`).
Flash then called the ebook tool four times, wandered off probing `/proc`, and
timed out. Sonnet answered the same kind of ask with one call in 75s. After the
criteria change, a 10-message check went 10/10: five book/file asks complex
(`p_complex` 0.83–1.0), and time, gold price, a joke and a reminder simple.

Code: `src/infrastructure/agy/model_router.py`, called from `_run_reply` in
`src/infrastructure/reply/runner.py`.

## Who decides: Jev

The pick is made by **Jev**, TypeSafe's *decision* model, through OpenRouter's
**Decisions API** (`POST https://openrouter.ai/api/alpha/decisions`). Jev
generates no text. It answers questions about a `state` with probabilities. We
send one `choice` question whose two options *are* the two model names (each with
a one-line description), and Jev's `choice` is the model to run.

- **`state`** = the pending trigger message(s) (or the saved instruction on a
  scheduled run) plus the **6 most recent history lines**, each clipped to 300
  chars. Images are shown as `[ảnh]` and are not sent. The history is there so
  follow-ups route correctly: "thế còn HPG?" after a VN-Index question goes to
  the complex model, "thêm cái nữa" after a joke stays on Helium.
- One pick per run. A batch of several pending triggers goes in together and
  shares one model.
- Measured: **~0.65s**, **~$0.00002** per call (input tokens only), 9/9 on a
  Vietnamese test set.
- `ROUTER_MODEL` defaults to the **`~typesafe/jev-latest`** alias, so new Jev
  releases are picked up without a deploy. The concrete version that answered is
  logged (`jev=typesafe/jev-1.13-…`). If routing drifts after a release, pin
  `ROUTER_MODEL=typesafe/jev-1.13`.

### Not `jev-router`, not `/chat/completions`

Two things that look right and are not:

- **`~typesafe/jev-latest` on `/chat/completions`** returns 400 ("a decisions
  model and cannot be used with the chat/completions endpoint").
- **`typesafe/jev-router`** works on `/chat/completions`, but it is a different
  product. It *forwards the prompt to some upstream chat model* (seen: GPT,
  Claude, DeepSeek) and took 1.3–6s. Asked to classify, DeepSeek once ignored the
  JSON schema and wrote a full answer to the user's question instead.

## Order of a run

1. Lock, history, memory, media and session key, as before.
2. 👀 reaction and typing indicator go out.
3. **Jev picks the model** (bounded by `ROUTER_TIMEOUT_SECONDS`, 5s).
4. `agy --model <pick> --print-timeout <that model's budget>`.
5. A transient-error retry (see [replies.md](replies.md#one-retry-for-upstream-blips))
   reuses the same model and what is left of *its* budget.
6. If the complex model hits a **quota** error (its account allowance is spent,
   e.g. Claude's "Individual quota reached"), **times out**, opens with an
   **error before any output** (`model_error`, killed at once), or is **not a
   model `agy` knows** (`unknown_model`, withdrawn or misspelt), and nothing was
   sent yet, the run is redone once on `AGY_MODEL` with that model's full budget.
   See [replies.md](replies.md#fallback-to-the-default-model). The worst case is
   a complex question answered by Helium, never silence. Three caveats (written
   for Argon, not re-checked on Neon):
   - The quota check matches the word "quota" in `agy`'s stderr, which has only
     been seen in Claude's message.
   - If Argon and Hydrogen share one Gemini allowance (unverified; both are
     Gemini 4), running out stops both, and the fallback has nowhere to go.
     How Hydrogen's allowance compares with Flash's is also unknown, and it
     now handles every run that is not routed to Argon.
   - A real timeout fallback only starts after Argon's whole 480s, so that
     reply arrives 8–16 min after the question. Argon failing upstream is
     caught earlier, at its first `error_message` (`model_error`).

## Persona across models

Both models get the same persona (`src/shared/persona.py`). The original one-line
"giọng hài hước, châm biếm nhẹ" was enough for Gemini, but Claude Sonnet read it
as a polite assistant: users found it humourless (that is why prod went back from
`claude-sonnet-5-5-medium` to Gemini on 2026-10-07), and it closed analyses with
boilerplate ("số liệu chỉ tham khảo, quyết định là của sếp"). The persona now
spells it out: a cheeky friend, not an assistant; a joke in most replies even in
serious analysis; banned assistant phrases and closing disclaimers; and the
limits (no looks / family / region / gender jokes, ease off when someone is
genuinely upset). Re-test **both** models after editing it. Both routed models
are Gemini now, so the original reason for pushing jokes hard is mostly gone.

It used to say "at least one joke per reply" and "đá xéo chuyện cũ trong nhóm".
Together with a single salty fact in chat memory (a member's losing stock), that made
the bot tack the same jab onto *every* reply — including answers to someone else
about petrol — and each repetition sitting in the history window reinforced the
next. The persona then said: joke at the person asking and the topic asked; bring
up someone's backstory only when they are in the conversation or the topic
matches; skip any jab already used in the recent `[Gen Đần]` history lines.

That fixed the repeated *content* but not the repeated *shape*. With "a joke in
most replies, even in serious analysis" still in the persona and a cà-khịa
reminder as the last instruction before `SECRET_GUARD`, almost half of the long
prod replies (31/70, late Oct 2026) ended in the same closer — "tính X hay Y dị
anh Gơ?" — and the no-repeat rule never caught it because each jab was new. Bot
replies also averaged ~580 characters against a human median of ~24. Users found
it rigid. Since 2026-11-03 the persona aims at "a member of the group":

- **Voice** — mirror how the *humans* in the history window write (abbreviations,
  slang, how they address each other), plus the `Giọng nhóm` line in chat memory
  (see [memory-and-history.md](memory-and-history.md#the-giọng-nhóm-line)). Not the
  old `[Gen Đần]` lines — they carry exactly the style being dropped.
- **Length by question** — one line for chit-chat, a few sentences for a factual
  question, long only when asked to summarise, report or analyse.
- **Jokes are the exception** — only when the topic is actually funny. The
  "tính X hay Y dị…?" closer and ending every reply with a question back at the
  asker are banned by name, and the no-repeat rule covers openings and closings,
  not just jabs.
- **Per-person requests in memory win** — "gọi chúa công", "cấm khịa sếp" and the
  like override the calmer default for that person.

The closing reminder after the trigger was rewritten to match. Changing only the
persona is not enough: that reminder is the last instruction the model reads.

**Expect a lag after deploying a persona change:** the 30-line window of every
busy topic is full of the bot's own replies in the old style, and the model copies
them until they scroll out. Test a new persona in a quiet chat.

**Known limit:** history is per forum topic, so a jab used in one topic is
invisible from another topic of the same group and may be reused there.

## When Jev fails

Routing **never blocks a reply**. Any router failure (no key, timeout, HTTP
error, an answer that is not one of the two names) falls back to `AGY_MODEL` with
its normal budget. Worst case is a complex question answered by Helium, never
silence. The `by=` field of the `model routed` log line says which case it was.
See [operations.md](operations.md).

Turn routing off by leaving `OPENROUTER_API_KEY` empty (or setting
`AGY_MODEL_COMPLEX` equal to `AGY_MODEL`).

## Judging the picks

Every run logs one line with everything needed to grade the pick afterwards:

```
model routed thread_id=1 model=gemini-4-neon-medium by=jev p_complex=0.99 confidence=0.98
  timeout=480s router_ms=1302 jev=typesafe/jev-1.13-20260917
  jev_id=gen-dec-1791530404-TK8BtVLvaEIOYbJcwr7L context_lines=2 asks=["[Quân]: thế còn HPG?"]
```

- `asks=` is the pending message text Jev judged (clipped). `context_lines=` is
  how many history lines it saw alongside.
- `p_complex` is Jev's probability for the complex model. Picks near 0.5 are
  the borderline ones worth reviewing. `confidence` is Jev's own certainty.
- `jev_id` finds the call in the OpenRouter activity log. `jev=` tells you
  whether a new Jev release changed things.
- The `agy run finished` line for the same `thread_id` right after says how it
  went on that model (elapsed, tools, outcome). Complex picks that finish in a few
  seconds with no tools, or Helium picks that time out, are misroutes. (A
  complex pick that ends `outcome=unknown_model` is not a misroute: the model is
  gone. See above.)

On the VPS (journald, kept across deploys):

```bash
journalctl -t telegram_agy-worker-1 --since "7 days ago" --no-pager \
  | grep -E "model routed|agy run finished" | sed 's/ conversation_id=.*//'
# just the picks, sorted by p_complex (borderline ones sit around 0.5):
journalctl -t telegram_agy-worker-1 --since "7 days ago" --no-pager | grep "model routed" \
  | grep -oE "model=\S+ by=\S+ p_complex=\S+|asks=.*" | paste - - | sort -t= -k4 -n
```

## Timeouts

The complex model is slower and complex asks are tool-heavy (web searches,
several steps), so it gets its own budget. The Celery soft/hard limits, the per-thread Redis lock
TTL, the lock-wait retries and the session key's TTL are sized for the **whole
reply**: the complex model's budget **plus** a full Helium fallback after it
(`Settings.reply_timeout_max`, 480 + 480 on prod; only the Helium budget when
routing is off). If any of them is shorter, Celery SIGKILLs the fallback, or the
lock expires mid-run and lets a second reply race in.

### Teen code and split bubbles (2026-11-27)

Replies read as "an assistant" even in a casual voice because they arrive as one
tidy paragraph. The persona now has a `KIỂU NHẮN` section: lowercase, light teen
code (ko, đc, bít, rùi, nha, hihi…), a few exclamations, and chit-chat split into
2–4 one-line `send_chat_message` calls, `reply_to_tg_message_id` only on the first.
Knowledge answers and reports stay one message. Teen code is toned down when the
group writes formally. Wording was drafted then polished with `agy`.

### Language, invented details, time and links (2026-11-29)

These four rules come from a review of 10 days of prod chat:

- **Language.** The old rule was "reply in the other language if they wrote in
  one". So Tình's "what about SAP" got a full English paragraph, followed by
  "nhầm, nói tiếng Việt đi bro". The bot now always answers in Vietnamese,
  including a short English ask. It switches only when the person really doesn't
  speak Vietnamese or asks for another language by name.
- **No invented details.** `KHÔNG BỊA chi tiết` bans making up times, places,
  numbers or names that history, memory or search results don't contain,
  especially when organising a kèo or messaging on someone's behalf. It also
  notes that an old memory line ("đang rủ đi X") is not today's plan. See
  [memory-and-history.md](memory-and-history.md#keeping-it-small) for the
  invented badminton kèo.
- **Time budget.** `THỜI GIAN` gives the model the real per-turn limit
  (`AGY_TIMEOUT_SECONDS`, in minutes). Translating a whole chapter or summarising
  a whole book gets a plain "a turn can't do that" plus a smaller piece of the
  job, not "chờ tui xíu" and then a timeout. Before this rule, a "dịch thử chương
  2" ran 51 steps, hit 480s, and the group asked "hết token rồi hả".
- **Links.** `ĐỌC LINK` (tool block) plus a line in the closing instruction
  whenever the trigger contains a URL. If the question is about the link, fetch
  it first with `curl -sL --max-time 15 '<link>'` and strip the HTML. Don't
  `search_web` the link or its title. If the link only rides along with another
  ask (a reminder carrying a Meet link), leave it alone. The wording lives in
  `LINK_FETCH_HINT` (`src/shared/persona.py`).
  - **Why not `read_url_content`?** `agy` 1.5.18 lists it in its `init` event,
    but no model can call it. Asked by name, Hydrogen says it has no such tool,
    Argon uses `curl`, and Flash spends about 10 steps looking for it. Prod last
    called it on 2026-11-03.
  - **Why the per-trigger line?** The general rule alone was ignored: the model
    passed the URL itself to `search_web`.
  - **Why single quotes?** The URL comes from chat, and inside double quotes a
    `$(…)` in it would run.
  - **Result.** The 2026-11-21 case used to be two title searches (102s and
    238s), six `search_history` calls, and a timeout. Now it is `curl` as the
    first tool (under 1s) and a reply in about 60s.
  - `search_history` is also capped at 2 calls per turn.

### Gen Z slang vocabulary (2026-11-28)

`KIỂU NHẮN` also carries a `TIẾNG LÓNG GIỚI TRẺ` bullet: a themed word bank
(reactions: liệm, xỉu up xỉu down, u là trời; romance: dự án, dự án ma, thả thính,
simp; everyday: flex, chill, cringe, ảo ma, gét gô…). Rules baked into the text:
0–2 slang words per bubble, fitted to the situation, rotate words already used in
recent `[Gen Đần]` lines (otherwise the model repeats one favourite), no heavy
swearing. Without the rotation rule a bank like this turns into the same two words
every reply, same failure as the old "tính X hay Y dị?" jab.

The bank was widened on the same day with praise/complaint, exclamation, social-media and address words (đỉnh của chóp, bay màu, ngâm tôm, ăn dưa, quay xe...). It is deliberately big; the 0–2-words-per-bubble and rotate-recent-words rules are what keep it from sounding forced, so don't drop them when trimming.

### Anime wibu-girl character (2026-11-29)

The bot's avatar became a chibi anime girl (messy long pastel-pink hair with a
black ribbon, big pink eyes, a fang, an excited open-mouthed grin, a white shirt), so the persona gained a `NHÂN VẬT`
line right after the opening: Gen Đần is a cute, genki, slightly tsundere wibu
girl who likes anime, manga, gacha games and cats, and refers to herself as
"tui". The line also describes the avatar, so the bot can describe itself when asked.

- **Character vs. group voice.** The character decides *who* she is and how she
  reacts. How she addresses people and how casual she gets still follow `GIỌNG`,
  the `Giọng nhóm` line and per-person requests in memory. The prompt says those win.
- **`CHẤT WIBU` bullet in `KIỂU NHẮN`.** It holds Japanese exclamations (sugoi,
  nani?!, yatta!, ganbatte…), community words (main, hào quang nhân vật chính,
  isekai, trung nhị, gacha, lệch rate…) and kaomoji instead of emoji. These
  words count toward the existing 0–2 slang words per bubble; they don't add to
  it. Kaomoji are at most one, every few messages.
- **No fixed suffix.** "nya", "desu", "~" and "uwu" are banned as per-message tics
  by name: a verbal tic repeated in every bubble is the same failure as the old
  "tính X hay Y dị?" closer. "nya" is allowed only when joking about cats.
- **Kept wholesome.** Suggestive tropes (ara ara, yamete, ecchi/hentai) are
  banned: the avatar is a childlike chibi.
- **`XƯNG HÔ WIBU` bullet.** Cute wibu address forms, used only now and then:
  Japanese suffixes on members' names (-kun, -chan, -san, -senpai, -sensei,
  -sama), "aniki", the little-sister "onii-chan ơi / onee-chan ơi / nii-san" when
  pleading or excited, "minna ơi" for the whole group, and "Đần-chan" as a
  self-reference when acting cute. When the bot can't tell someone's gender it uses
  -san or -chan, not onii/onee. With the boss, older people or serious topics it
  uses -san / -senpai or the group's own address, never -chan. A per-person
  address request in memory ("chúa công") overrides all of it. It also rotates
  between forms so nobody gets the same nickname every message.
- **Serious mode.** Knowledge answers, reports, lookups, scheduled messages and
  someone genuinely upset get no Japanese and no kaomoji.
- The closing instruction in `prompt_builder.py` repeats the character in half a
  clause, because the closing line is the last thing the model reads.
