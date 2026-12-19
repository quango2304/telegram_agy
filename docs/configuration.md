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
| `AGY_MODEL` | `gemini-helium-high` | The **simple** model: what every run uses unless the router picks `AGY_MODEL_COMPLEX` (see [model-routing.md](model-routing.md)). `agy models` lists options (2026-12: Gemini Helium, Gemini 4 Hydrogen / Neon / Carbon, Orchestrator; effort suffix `-low`/`-medium`/`-high`, Helium, Hydrogen and Neon also `-xhigh`). The list is per account and changes without notice: a name that drops off it fails every run with `outcome=unknown_model`. Avoid `-low` if Composio is enabled. Run it as the `agy` user inside the container — as root it says "Please sign in". |
| `AGY_TIMEOUT_SECONDS` | 300 | Budget for an `AGY_MODEL` run. |
| `AGY_MODEL_COMPLEX` | `gemini-4-neon-medium` | The **complex** model: market outlook, evaluation, multi-step reasoning. Was `gemini-4-argon-medium` until Argon was withdrawn (2026-12). If it is withdrawn, complex runs fall back to `AGY_MODEL` (`reason=unknown_model`) until this is changed. |
| `AGY_TIMEOUT_SECONDS_COMPLEX` | 480 | Budget for an `AGY_MODEL_COMPLEX` run. With routing on, the reply budget is this **plus** `AGY_TIMEOUT_SECONDS`, because a timed-out, quota-hit or unknown-model complex run falls back to a full `AGY_MODEL` run. The Celery soft/hard limits (+120 / +180), the thread lock TTL (+240) and the session key TTL are derived from it. |
| `OPENROUTER_API_KEY` | *(empty)* | Turns model routing on. Empty means every run uses `AGY_MODEL`. |
| `ROUTER_MODEL` | `~typesafe/jev-latest` | Jev model on OpenRouter's Decisions API. Pin e.g. `typesafe/jev-1.13` if a release changes routing. |
| `ROUTER_TIMEOUT_SECONDS` | 5 | End-to-end cap on the Jev call; past it the run falls back to `AGY_MODEL`. |
| `AGY_PROMPT_MAX_CHARS` | 60000 | Prompt cap; oldest history is dropped first, then memory truncated. |
| `AGY_MESSAGE_TRUNCATE_CHARS` | 2000 | Per-message cut in the history block. |
| `SESSION_TTL_SECONDS` | 600 | Lifetime of a run's `session_key`. |

## History, retention and search

| Key | Default | Notes |
|---|---|---|
| `CONTEXT_MESSAGE_LIMIT` | 30 | Messages per prompt. **Not** retention. Also the per-thread floor the cleanup job never deletes below. |
| `MESSAGE_RETENTION_DAYS` | 10 | Age after which messages are pruned hourly. |
| `HISTORY_SEARCH_LIMIT` | 20 | Max rows one `search_history` call returns. |

See [memory-and-history.md](memory-and-history.md).

## Images

| Key | Default | Notes |
|---|---|---|
| `MEDIA_MAX_PER_RUN` | 5 | Max images **and files** attached per reply (one shared budget). `0` disables both. Each image costs tokens and latency; each file a download of up to 20 MB. |
| `MEDIA_MAX_DOWNLOAD_MB` | 20 | Telegram's `getFile` ceiling anyway. |
| `MEDIA_CONTEXT_MESSAGES` | 10 | An otherwise-unlinked photo, sticker or file is attached when it is among this many messages before the trigger. `0` disables. Raising it makes more replies download images and files. See [media.md](media.md). |

See [media.md](media.md).

## Chat behaviour

| Key | Default | Notes |
|---|---|---|
| `REACTION_ACK` | 👀 | Reaction while a run is in flight. Empty disables. Must be an emoji Telegram allows bots to use. |
| `REACTION_FAILED` | 😴 | Replaces the ack when a run fails, so the chat can tell "gave up" from "still working". Empty keeps the ack. Telegram's bot list has 😴, not 💤. |
| `TRIGGER_MAX_AGE_MINUTES` | 30 | A trigger left unanswered longer than this (its run failed) is skipped, not answered by the next run. Never below `reply_timeout_max` + 5 min, however low it is set. See [replies.md](replies.md#stale-triggers-are-dropped). |
| `TELEGRAM_MAX_CHARS` | 4096 | Chunking threshold for long replies. |
| `TELEGRAM_MAX_FILE_MB` | 50 | `send_chat_file` ceiling. |

## Optional integrations

| Key | Notes |
|---|---|
| `COMPOSIO_API_KEY` | A `uak_…` **user** key. See [composio-and-files.md](composio-and-files.md). |
| `AGY_MCP_SERVERS_FILE` | **Set by the compose files on the worker only** (`/app/config/mcp_servers.json`). Don't put it in `.env`: every service reads `.env`, and the setup step would then run in bot, beat and mcp too. Empty means no external MCP servers. See [external-mcp-servers.md](external-mcp-servers.md). |

External MCP servers themselves are configured in `config/mcp_servers.json`, not
in `.env`. A `docker compose ... restart worker` is enough to pick up edits to
that file.

## Logging

`LOG_LEVEL` (default `INFO`), `LOG_FORMAT` (`plain` or `json`).

`LOG_DRIVER` is read by **`docker-compose.yml`**, not by the app: the Docker log
driver for the app services. Default `json-file`; set **`journald` on the VPS**.
json-file logs are deleted with the container, so every deploy used to wipe the
only record of failed runs. Docker Desktop has no journald, hence the default.
See [operations.md](operations.md) for reading old logs.
