"""Typed application settings.

Dynaconf loads ``.env`` + the process environment; a plain frozen ``@dataclass``
exposes it typed. Everything downstream reads :func:`get_settings`, never
``os.environ`` (KB ``04-config-secrets.md`` — deliberately not pydantic-settings).
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass
from functools import lru_cache

from dynaconf import Dynaconf

_dc = Dynaconf(load_dotenv=True, envvar_prefix=False)


def _str(key: str, default: str = "") -> str:
    val = _dc.get(key, default)
    return str(val) if val is not None else default


def _int(key: str, default: int) -> int:
    val = _dc.get(key, default)
    return int(val) if val is not None else default


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str
    telegram_bot_username: str  # without the leading @, used to strip mentions
    database_url: str
    celery_broker_url: str
    celery_result_backend: str
    redis_url: str

    agy_model: str = "gemini-4-hydrogen-medium"
    agy_timeout_seconds: int = 480
    # The `agent` service (one long-lived agy per chat).
    agent_url: str = "http://agent:8001"
    agent_port: int = 8001
    # Per-chat home directories: agy's conversations live here. A volume.
    sessions_dir: str = "/sessions"
    # Attachments on their way from the worker to the agent. A shared volume.
    media_dir: str = "/media-in"
    # An idle chat's agy process is stopped after this; the conversation stays
    # on disk and the next turn resumes it (~2-3s).
    agy_idle_seconds: int = 900
    # Once a conversation's context reaches this many tokens, it is compacted right
    # after the reply, while nobody is waiting (see ChatAgent._compact).
    agy_compact_tokens: int = 100_000
    agy_binary: str = "/usr/local/bin/agy"
    agy_user: str = "agy"
    agy_mcp_url: str = "http://mcp:8000/mcp"
    # Extra MCP servers (config/mcp_servers.json). Set by docker-compose on the
    # agent only; empty = just our own server. See docs/external-mcp-servers.md.
    agy_mcp_servers_file: str = ""

    # Optional Composio CLI. docker/entrypoint.sh runs `composio login` with this
    # (a uak_ user key); here for the prompt hint / visibility.
    composio_api_key: str = ""

    mcp_port: int = 8000
    # Most messages (all topics) handed over at once: when a conversation starts,
    # and when a group chatted a lot since the bot's last turn.
    session_catchup_limit: int = 200
    # Newest messages of each thread that retention never deletes.
    context_message_limit: int = 30
    telegram_max_chars: int = 4096
    telegram_max_file_mb: int = 50  # Bot API send_document ceiling
    agy_prompt_max_chars: int = 60_000
    agy_message_truncate_chars: int = 2_000

    # Retention: messages older than this are pruned hourly, except the newest
    # `context_message_limit` of each thread (a quiet thread keeps its context).
    message_retention_days: int = 10
    # Rows a single search_history call may return.
    history_search_limit: int = 20

    # Images handed to agy per run, chosen in priority order (the trigger's own
    # photo, then the photo it replies to, then the newest in the window). Each
    # one costs real input tokens. Bot API getFile caps downloads at 20 MB.
    media_max_per_run: int = 5
    media_max_download_mb: int = 20
    # Tier-3 fallback: a photo with no explicit link to the question (not on the
    # trigger, not the message it replies to) is attached when it is among this
    # many messages before the trigger. Catches albums and "photo, a comment,
    # then @bot about it". 0 disables.
    media_context_messages: int = 10

    # Emoji reacted onto a trigger message while the run is in flight ("seen").
    # Empty disables. Must be a reaction Telegram allows for bots.
    reaction_ack: str = "👀"
    # Swapped in for the ack when a run fails (silent, or died after a "chờ tí"),
    # so the chat can tell "gave up" from "still working". Empty keeps the ack.
    # Same rule: Telegram's bot reaction list has 😴 but no 💤.
    reaction_failed: str = "😴"

    # A trigger left unanswered longer than this (its run failed) is skipped
    # instead of being answered by the next run hours later. Floored at
    # reply_timeout_max + 300s, the longest a live trigger can wait.
    trigger_max_age_seconds: int = 1800

    # Shared dir (a named volume mounted in both agent and mcp) where agy drops
    # files it wants sent, one subdirectory per chat (see chat_outbox).
    outbox_dir: str = "/outbox"

    # Public sticker sets the bot can use in any chat, besides the ones people
    # there send themselves.
    sticker_sets: tuple[str, ...] = ()

    log_level: str = "INFO"
    log_format: str = "plain"  # plain | json

    @property
    def reply_timeout_max(self) -> int:
        """Longest one turn may take end to end: messages steered into it can
        stretch it to twice ``agy_timeout_seconds`` (see
        agy/session_pool.py), plus starting agy and cancelling. The Celery
        limits, the HTTP timeout and the run rows' TTL are sized from this."""
        return 2 * self.agy_timeout_seconds + 180

    @property
    def trigger_max_age_effective(self) -> int:
        """``trigger_max_age_seconds``, but never shorter than one full turn: a
        trigger can legitimately wait that long when it cannot join it."""
        return max(self.trigger_max_age_seconds, self.reply_timeout_max + 300)

    @property
    def agent_token(self) -> str:
        """Shared by worker and agent. ``agy`` runs next to the agent's port, so
        without it any chat could start turns in another. Derived rather than
        configured: both services already hold the bot token, agy never does."""
        return hmac.new(self.telegram_bot_token.encode(), b"agent", "sha256").hexdigest()

    def chat_uid(self, slot: int) -> int:
        """Linux uid of a chat (``slot`` = ``chat_sessions.id``)."""
        return 20_000 + slot

    def chat_outbox(self, uid: int) -> str:
        """Where that chat's agy drops files for ``send_chat_file``."""
        return f"{self.outbox_dir}/{uid}"


@lru_cache
def get_settings() -> Settings:
    token = _str("TELEGRAM_BOT_TOKEN")
    database_url = _str("DATABASE_URL")
    missing = [
        name
        for name, value in (("TELEGRAM_BOT_TOKEN", token), ("DATABASE_URL", database_url))
        if not value
    ]
    if missing:
        raise RuntimeError(f"Required settings are empty: {', '.join(missing)}. Check your .env.")

    return Settings(
        telegram_bot_token=token,
        telegram_bot_username=_str("TELEGRAM_BOT_USERNAME").lstrip("@"),
        database_url=database_url,
        celery_broker_url=_str("CELERY_BROKER_URL", "redis://redis:6379/0"),
        celery_result_backend=_str("CELERY_RESULT_BACKEND", "redis://redis:6379/1"),
        redis_url=_str("REDIS_URL", "redis://redis:6379/2"),
        agy_model=_str("AGY_MODEL", "gemini-4-hydrogen-medium"),
        agy_timeout_seconds=_int("AGY_TIMEOUT_SECONDS", 480),
        agent_url=_str("AGENT_URL", "http://agent:8001").rstrip("/"),
        agent_port=_int("AGENT_PORT", 8001),
        sessions_dir=_str("SESSIONS_DIR", "/sessions"),
        media_dir=_str("MEDIA_DIR", "/media-in"),
        agy_idle_seconds=_int("AGY_IDLE_SECONDS", 900),
        agy_compact_tokens=_int("AGY_COMPACT_TOKENS", 100_000),
        agy_binary=_str("AGY_BINARY", "/usr/local/bin/agy"),
        agy_user=_str("AGY_USER", "agy"),
        agy_mcp_url=_str("AGY_MCP_URL", "http://mcp:8000/mcp"),
        agy_mcp_servers_file=_str("AGY_MCP_SERVERS_FILE"),
        composio_api_key=_str("COMPOSIO_API_KEY"),
        mcp_port=_int("MCP_PORT", 8000),
        context_message_limit=_int("CONTEXT_MESSAGE_LIMIT", 30),
        session_catchup_limit=_int("SESSION_CATCHUP_LIMIT", 200),
        telegram_max_chars=_int("TELEGRAM_MAX_CHARS", 4096),
        telegram_max_file_mb=_int("TELEGRAM_MAX_FILE_MB", 50),
        outbox_dir=_str("OUTBOX_DIR", "/outbox"),
        agy_prompt_max_chars=_int("AGY_PROMPT_MAX_CHARS", 60_000),
        agy_message_truncate_chars=_int("AGY_MESSAGE_TRUNCATE_CHARS", 2_000),
        message_retention_days=_int("MESSAGE_RETENTION_DAYS", 10),
        history_search_limit=_int("HISTORY_SEARCH_LIMIT", 20),
        media_max_per_run=_int("MEDIA_MAX_PER_RUN", 5),
        media_max_download_mb=_int("MEDIA_MAX_DOWNLOAD_MB", 20),
        media_context_messages=_int("MEDIA_CONTEXT_MESSAGES", 10),
        reaction_ack=_str("REACTION_ACK", "👀"),
        reaction_failed=_str("REACTION_FAILED", "😴"),
        trigger_max_age_seconds=_int("TRIGGER_MAX_AGE_MINUTES", 30) * 60,
        sticker_sets=tuple(
            n for n in _str("STICKER_SETS", "UtyaDuck,HotCherry").replace(",", " ").split() if n
        ),
        log_level=_str("LOG_LEVEL", "INFO"),
        log_format=_str("LOG_FORMAT", "plain"),
    )
