# Persona: how it got this way

What the bot sounds like is one file, `src/shared/persona.py`, and most lines in
it exist because something went wrong in a real chat. Read this before trimming
or rewording them. How the text reaches the model:
[replies.md](replies.md#what-the-model-is-told).

## From "assistant" to "member of the group"

The persona is `src/shared/persona.py`. The original one-line
"giọng hài hước, châm biếm nhẹ" was enough for Gemini, but Claude Sonnet read it
as a polite assistant: users found it humourless (that is why prod went back from
`claude-sonnet-5-5-medium` to Gemini on 2026-10-07), and it closed analyses with
boilerplate ("số liệu chỉ tham khảo, quyết định là của sếp"). The persona now
spells it out: a cheeky friend, not an assistant; a joke in most replies even in
serious analysis; banned assistant phrases and closing disclaimers; and the
limits (no looks / family / region / gender jokes, ease off when someone is
genuinely upset). The bot runs on Gemini only now, so the original reason for
pushing jokes hard is mostly gone.

It used to say "at least one joke per reply" and "đá xéo chuyện cũ trong nhóm".
Together with a single salty fact in chat memory (a member's losing stock), that made
the bot tack the same jab onto *every* reply — including answers to someone else
about petrol — and each repetition sitting in the history reinforced the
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

- **Voice** — mirror how the *humans* in the chat write (abbreviations,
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
persona was not enough. The reminder is now the last paragraph of the standing
instructions (`build_instructions`).

**Expect a lag after deploying a persona change.** The new text reaches a chat on
its next turn, but the conversation still holds every reply in the old style, and
the model copies them until compaction drops them. Test a new persona in a chat
with no history.

## Teen code and split bubbles (2026-11-27)

Replies read as "an assistant" even in a casual voice because they arrive as one
tidy paragraph. The persona now has a `KIỂU NHẮN` section: lowercase, light teen
code (ko, đc, bít, rùi, nha, hihi…), a few exclamations, and chit-chat split into
2–4 one-line `send_chat_message` calls, `reply_to_tg_message_id` only on the first.
Knowledge answers and reports stay one message. Teen code is toned down when the
group writes formally. Wording was drafted then polished with `agy`.

## Language, invented details, time and links (2026-11-29)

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
- **Links.** `ĐỌC LINK` (tool block) plus a line in the turn's message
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

## Gen Z slang vocabulary (2026-11-28)

`KIỂU NHẮN` also carries a `TIẾNG LÓNG GIỚI TRẺ` bullet: a themed word bank
(reactions: liệm, xỉu up xỉu down, u là trời; romance: dự án, dự án ma, thả thính,
simp; everyday: flex, chill, cringe, ảo ma, gét gô…). Rules baked into the text:
0–2 slang words per bubble, fitted to the situation, rotate words already used in
recent `[Gen Đần]` lines (otherwise the model repeats one favourite), no heavy
swearing. Without the rotation rule a bank like this turns into the same two words
every reply, same failure as the old "tính X hay Y dị?" jab.

The bank was widened on the same day with praise/complaint, exclamation, social-media and address words (đỉnh của chóp, bay màu, ngâm tôm, ăn dưa, quay xe...). It is deliberately big; the 0–2-words-per-bubble and rotate-recent-words rules are what keep it from sounding forced, so don't drop them when trimming.

## Anime wibu-girl character (2026-11-29)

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
- The last paragraph of `build_instructions` repeats the character in half a
  clause.
