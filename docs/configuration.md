# Configuration

Dynaconf loads `.env` plus the process environment; a frozen `@dataclass`
(`src/infrastructure/config.py`) exposes it typed. Everything downstream reads
`get_settings()`, never `os.environ`.

`.env` is gitignored. `.env.example` is the template and carries inline notes.

> **Changing a value requires recreating containers**, not restarting them:
> `docker compose ... up -d`. `docker restart` does **not** re-read `env_file`.

## Required

| Key | Value |
|---|---|
| `TELEGRAM_BOT_TOKEN` | from [@BotFather](https://t.me/BotFather) → `/newbot` |
| `TELEGRAM_BOT_USERNAME` | the bot's username **without `@`**. Used to strip the handle out of question text. Blank still works; the handle just isn't stripped. |
| `DATABASE_URL` | asyncpg URL. `ALEMBIC_DATABASE_URL` is the psycopg2 equivalent for migrations. |

Everything else has a working default for local Docker.

## Model and runtime

| Key | Default | Notes |
|---|---|---|
| `AGY_MODEL` | `gemini-4-hydrogen-medium` | The one model, for every chat. Not Helium: it sometimes writes its answer as text instead of sending it, see [replies.md](replies.md#forgetting-to-report). `agy models` lists options (2026-12: Gemini Helium, Gemini 4 Hydrogen / Neon / Carbon, Orchestrator; effort suffix `-low`/`-medium`/`-high`, Helium, Hydrogen and Neon also `-xhigh`). The list is per account and changes without notice: a name that drops off it fails every turn with `error=unknown_model`. Avoid `-low` if Composio is enabled. Run it as the `agy` user inside the `agent` container — as root it says "Please sign in". |
| `AGY_TIMEOUT_SECONDS` | 480 | Budget for one turn. A message that joins the running turn renews it, up to twice this in total. The Celery soft/hard limits, the HTTP timeout and the run rows' TTL are derived from it (`Settings.reply_timeout_max`). It is also stated in the instructions, so changing it re-sends them to every chat. |
| `AGY_COMPACT_TOKENS` | 100000 | Context size at which a conversation is compacted, right after a reply. Higher keeps more detail but makes every reply dearer. See [replies.md](replies.md#long-conversations-compaction). |
| `AGY_IDLE_SECONDS` | 900 | An idle chat's `agy` process (~280 MB) is stopped after this. The conversation stays; the next turn resumes it in 1–2s. |
| `SESSION_CATCHUP_LIMIT` | 200 | Most messages one turn hands over: a new conversation's history, or what a group wrote since the last turn. |
| `AGY_PROMPT_MAX_CHARS` | 60000 | Cap on one turn's text; the oldest messages are dropped first. |
| `AGY_MESSAGE_TRUNCATE_CHARS` | 2000 | Per-message cut. |
| `AGENT_URL` | `http://agent:8001` | Where the worker finds the `agent` service (`AGENT_PORT`). |
| `SESSIONS_DIR`, `MEDIA_DIR` | `/sessions`, `/media-in` | Volume mount points: the chats' homes, and attachments on their way from worker to agent. |

## History, retention and search

| Key | Default | Notes |
|---|---|---|
| `CONTEXT_MESSAGE_LIMIT` | 30 | Per-thread floor the cleanup job never deletes below. Also how far back attachments are looked for. |
| `MESSAGE_RETENTION_DAYS` | 10 | Age after which messages are pruned hourly. |
| `HISTORY_SEARCH_LIMIT` | 20 | Max rows one `search_history` call returns. |

See [memory-and-history.md](memory-and-history.md).

## Images

| Key | Default | Notes |
|---|---|---|
| `MEDIA_MAX_PER_RUN` | 5 | Max images **and files** attached per hand-over (one shared budget). `0` disables both. Each image costs tokens and latency; each file a download of up to 20 MB. |
| `MEDIA_MAX_DOWNLOAD_MB` | 20 | Telegram's `getFile` ceiling anyway. |
| `MEDIA_CONTEXT_MESSAGES` | 10 | An otherwise-unlinked photo, sticker or file is attached when it is among this many messages before the trigger. `0` disables. Raising it makes more replies download images and files. See [media.md](media.md). |

See [media.md](media.md).

## Chat behaviour

| Key | Default | Notes |
|---|---|---|
| `REACTION_ACK` | 👀 | Reaction while a run is in flight. Empty disables. Must be an emoji Telegram allows bots to use. |
| `REACTION_FAILED` | 😴 | Replaces the ack when a run fails, so the chat can tell "gave up" from "still working". Empty keeps the ack. Telegram's bot list has 😴, not 💤. |
| `TRIGGER_MAX_AGE_MINUTES` | 30 | A trigger left unanswered longer than this (its run failed) is skipped, not answered by the next turn. Never below `reply_timeout_max` + 5 min, however low it is set. See [replies.md](replies.md#stale-triggers-are-dropped). |
| `STICKER_SETS` | `UtyaDuck,HotCherry` | Public sticker sets the bot may use in every chat, on top of the ones people there send. See [mcp-tools.md](mcp-tools.md#stickers). |
| `TELEGRAM_MAX_CHARS` | 4096 | Chunking threshold for long replies. |
| `TELEGRAM_MAX_FILE_MB` | 50 | `send_chat_file` ceiling. |

## Optional integrations

| Key | Notes |
|---|---|
| `COMPOSIO_API_KEY` | A `uak_…` **user** key. See [composio-and-files.md](composio-and-files.md). |
| `AGY_MCP_SERVERS_FILE` | **Set by the compose files on the agent only** (`/app/config/mcp_servers.json`). Don't put it in `.env`: every service reads `.env`, and the setup step would then run in every other service too. Empty means no external MCP servers. See [external-mcp-servers.md](external-mcp-servers.md). |

External MCP servers themselves are configured in `config/mcp_servers.json`, not
in `.env`. A `docker compose ... restart agent` is enough to pick up edits to
that file.

## Logging

`LOG_LEVEL` (default `INFO`), `LOG_FORMAT` (`plain` or `json`).

`LOG_DRIVER` is read by **`docker-compose.yml`**, not by the app: the Docker log
driver for the app services. Default `json-file`; set **`journald` on the VPS**.
json-file logs are deleted with the container, so every deploy used to wipe the
only record of failed runs. Docker Desktop has no journald, hence the default.
See [operations.md](operations.md) for reading old logs.
