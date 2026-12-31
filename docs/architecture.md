# Architecture

Gen Đần listens in Telegram groups, forum topics and DMs, stores every message it
can see into PostgreSQL, and answers when it is **mentioned**, **replied to**, or
**DM'd**. The answers come from the locally-authed **Antigravity CLI (`agy`)**. It
runs in ACP mode, as one endless conversation per chat, and sends its replies
itself through an MCP server this project hosts.

```
   Telegram ──long poll──▶  bot (1 replica)
                            stores every message, enqueues triggers
                                   │ celery task (message row id only)
                                   ▼
                            redis  ◀────────▶  worker (N replicas)
                            broker + locks         collects the chat's new messages
                                   ▲               │ HTTP: /turn, /steer
                            beat (1 replica)       ▼
                            hourly cleanup     agent (1 replica)
                            + scheduled        one `agy acp` process per chat,
                              dispatch         each as its own Linux user
                                   │               │ MCP tool calls      └──▶ external MCP servers
                                   │               ▼                          (config/mcp_servers.json)
                                   │           mcp (holds the bot token)
                                   │           send_chat_message ──▶ Telegram
                                   │           update_memory, search_history, schedule_* …
                                   ▼               │
                            ┌─────────────────────────────────┐
                            │            postgres              │
                            └─────────────────────────────────┘
```

## Chat, conversation, topic

- A **chat** (`chat_id`) is a DM or a whole group, with all its forum topics. It
  has exactly **one conversation**, in `chat_sessions`. The conversation, the
  running turn, chat memory, history search and scheduled tasks all belong to it.
- A **chat thread** is `(chat_id, topic_id)`: where a message was posted and where
  its answer goes. A DM or plain group is `topic_id = 0`.
- A **run** (`reply_runs`) is one thing waiting for an answer: a trigger message
  or a due scheduled task. It lives as long as the turn that handles it.

One conversation per group is what lets the bot answer in topic A using something
said in topic B. See [replies.md](replies.md).

## Services

All run from one image except `db` / `redis`.

| Service | Command | Replicas |
|---|---|---|
| `db` | `postgres:16-alpine` | 1 |
| `redis` | `redis:7-alpine` | 1 |
| `bot` | `python -m src.entrypoints.bot` | **exactly 1** |
| `worker` | `celery … worker -Q replies,maintenance -c 8` | N |
| `agent` | `python -m src.entrypoints.agent` | **exactly 1** |
| `beat` | `celery … beat` (hourly cleanup + per-minute scheduled dispatch) | **exactly 1** |
| `mcp` | `python -m src.entrypoints.mcp` (holds `TELEGRAM_BOT_TOKEN` to send) | 1 |

- **`agent` must stay at 1.** It holds every chat's `agy` process, and a
  conversation must have a single process writing it.
- **`bot` must stay at 1** — only one process may long-poll a token.
- **`beat` must stay at 1** — a second scheduler doubles every scheduled job.
- **`worker` scales freely.** Ordering comes from Redis locks per chat. A running
  turn holds one worker slot that only waits for HTTP. A message that joins the
  turn needs a second slot for a moment, hence `-c 8`.
- **Only `agent` runs `agy`**, so only it mounts `config/` and the OAuth token,
  and checks the external MCP servers at start
  ([external-mcp-servers.md](external-mcp-servers.md)).

## The agent service

`src/infrastructure/agy/`:

| File | Role |
|---|---|
| `acp.py` | JSON-RPC over the stdio of `agy acp`. Its docstring lists the verified ACP behaviour. |
| `session_pool.py` | One `ChatAgent` per chat: process, home directory, turns, steering, compaction, idle stop |
| `turn.py` | What worker and agent say to each other |
| `agent_client.py` | The worker's HTTP client. Never raises |
| `prompt_builder.py` | Every text the model gets. Pure |

- **Processes come and go, conversations stay.** An idle process (~280 MB) is
  stopped after `AGY_IDLE_SECONDS` and resumed from disk on the next turn (1–2s).
  A deploy does the same to all of them.
- **The conversations are files in the `agy_sessions` volume**, one home directory
  per chat (`/sessions/<uid>`). Deleting that volume makes the bot forget
  everything but `chat_memories` and the stored messages.
- **`session/set_model` follows every start.** A resumed conversation comes back
  on the account's default model, not ours.
- **`loop="asyncio"`** in `entrypoints/agent.py` is needed: uvloop's subprocesses
  take no `umask`.
- `POST /turn` answers when the turn is over. `POST /steer` adds a message to the
  running turn. Both need a bearer token derived from the bot token, because the
  chats' own shell commands run in the same container.

## Layering

`src/` follows a domain / application / infrastructure / delivery split:

- `domain/` — entities and repository Protocols. No I/O.
- `application/` — use cases (currently message ingest).
- `infrastructure/` — SQLAlchemy repositories, the Unit of Work, Celery tasks, the
  `agy` client and session pool, the prompt builder, the Telegram sender.
- `delivery/` — the PTB handlers and the MCP server.

### One rule worth knowing

`SqlAlchemyUnitOfWork.__aexit__` always rolls back before closing, and a rollback
**expires every ORM instance the session loaded**. So anything needed after an
`async with uow_factory() as uow:` block must be copied out to primitives *inside*
the block. Reading a lazily-loaded attribute afterwards raises
`DetachedInstanceError`.

## Stack

Python 3.13 · uv · SQLAlchemy 2.0 async + asyncpg · Alembic · Celery 5 + Redis ·
python-telegram-bot v22 (long polling) · `mcp` SDK v2 (`MCPServer`) ·
Starlette + uvicorn · `dependency-injector` · Dynaconf + frozen `@dataclass`
Settings · ruff + ty · Docker Compose.
