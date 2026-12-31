# Running and troubleshooting

## Commands

```bash
make dev        # build + start the whole dev stack (hot-reload)
make logs       # tail everything
make ps         # service status
make shell      # bash in the agent container (where agy runs)
make migrate    # alembic upgrade head
make verify     # ruff check + format check + ty + compileall
make fmt        # auto-fix and format
make down       # stop the stack
```

Production equivalents: `make prod`, `make prod-logs`, `make prod-ps`,
`make prod-down`. See the deploy section of the root README.

## Migrations

Migrations auto-apply from the `bot` entrypoint on start. `make migrate` is the
hand-run fix if that service didn't come up.

```bash
make gen-migration msg="describe_change"
```

Two things `--autogenerate` cannot express and will try to **drop** if you let it:
the `messages.tsv` generated column and its GIN index. Those are hand-written in
`a1c7e2b40f19`. After any schema change, run autogenerate once and confirm it
produces an empty migration — then delete that file.

> If you generate a migration and delete the file, make sure it was never applied
> first. A container restart runs `alembic upgrade head` on its own, and a deleted
> but applied revision leaves the DB pointing at a revision that no longer exists
> (`Can't locate revision identified by …`). Fix by re-stamping:
> `UPDATE alembic_version SET version_num='<real head>';`

## Making a change take effect (dev)

On prod, check that `make prod` really replaced the containers
(`docker compose -f docker-compose.yml ps` shows a fresh uptime). On 2026-12-19
it built a new image but left `bot`, `worker`, `beat` and `mcp` running the old
one; `docker compose -f docker-compose.yml up -d --force-recreate --no-deps mcp agent
bot worker beat` fixed it. The cause is unknown.

Restarting `agent` cuts off the turns that are running: they end as
`error=agent_lost` with a 😴, and are not redone. Before a deploy, check that the
last `agent turn start` line has its `agent turn done`.

Two traps, both of which look like "my change did nothing":

- **Only `bot` and `mcp` hot-reload.** They run under `watchfiles`; `worker`,
  `agent` and `beat` do not. After editing `runner.py`, `prompt_builder.py`,
  `persona.py`, `session_pool.py` or the repositories, run
  `docker compose -f docker-compose.dev.yml restart worker agent`.
- **Config changes need containers recreated**, not restarted:
  `docker compose ... up -d`. `docker restart` does **not** re-read `env_file`.

When a test result looks like the old behaviour, check these before debugging the
code.

## Upgrading `agy`

`agy` lives in the image, not on the host: `Dockerfile` / `Dockerfile.dev` run the
installer in a layer that Docker caches forever. To get a newer CLI, bump
`ARG AGY_CLI_REFRESH` (any new value; use the date) in **both** Dockerfiles, then
`git pull && make prod`. Check with
`docker compose -f docker-compose.yml exec -u agy agent agy --version`.

After an upgrade, re-run `agy models` the same way: the model list is per account
and can change with the CLI (Argon disappeared this way around 2026-12-01). Test one
multi-turn chat too: the ACP behaviour listed in `acp.py` was checked on 1.6.6 and is
not a promise. The OAuth token is bind-mounted from the
host, so an upgrade does not need a new sign-in.

## Upgrading the video and file tools

`yt-dlp` stops working whenever TikTok or YouTube change something, and it is baked
into the image like `agy`. Bump `ARG TOOLS_REFRESH` in **both** Dockerfiles and
deploy. To check a link from the server:

```bash
docker compose -f docker-compose.yml exec -u agy -w /tmp agent xem-video '<link>'
```

## Resetting a chat's conversation

The next turn starts a new one from the newest `SESSION_CATCHUP_LIMIT` messages. Chat
memory is kept.

```bash
docker compose -f docker-compose.yml exec db sh -c 'psql -U $POSTGRES_USER $POSTGRES_DB \
  -c "update chat_sessions set acp_session_id = null where chat_id = <chat_id>"'
```

## Troubleshooting

| Symptom | Cause |
|---|---|
| MCP calls fail with `421 Misdirected Request` | `TransportSecuritySettings.allowed_hosts` doesn't list `mcp` / `mcp:*`. |
| MCP server raises `RuntimeError: Task group is not initialized` | The Starlette app isn't running `mcp.session_manager.run()` in its lifespan. Use the app returned by `streamable_http_app()` directly. |
| `bot` container exits immediately | `TELEGRAM_BOT_TOKEN` empty/wrong, or a migration error — check the log. |
| Bot said "chờ tí" / "để tui lo" and then nothing | The turn timed out after sending the placeholder: `agy failed after sending … error=timeout`. `stuck=` in `agent turn done` names the step it was on. If the outcome is `ok`, it wrote the result as plain text: look for `agent turn reminded to report`, whose `text=` is that result. See [replies.md](replies.md#forgetting-to-report). |
| `agy called no send tool` and nothing in the chat | `agy` answered in plain text instead of calling `send_chat_message`. `text=` in `agent turn done` shows it when no tool was used at all. It was already reminded once in the same turn (`agent turn reminded to report`). By design there is no other fallback. |
| `send_chat_message` fails with a Telegram error | The `mcp` service is missing `TELEGRAM_BOT_TOKEN`, or the bot was removed from the chat. |
| A file or message is sent 2–4 times | Something after the send raised, so MCP marked the tool failed and `agy` retried. Post-effect code must never raise — see [mcp-tools.md](mcp-tools.md). |
| `DetachedInstanceError` | An ORM attribute was read after its UoW block closed. Copy primitives out inside the block — see [architecture.md](architecture.md). |
| Bot ignores messages in a group | It only answers on @-mention or a reply to itself. Not a bug — see [replies.md](replies.md). |
| DB errors on first boot | Run `make migrate` once. |
| `agent` restarts in a loop right after start; log says `mcp_servers.json invalid` | A mistake in `config/mcp_servers.json`. The agent refuses to start on purpose. Every problem is logged on its own line. Fix the file, then `restart agent`. See [external-mcp-servers.md](external-mcp-servers.md). |
| Suddenly **every** turn ends `outcome=timeout` or `start_failed` | An external MCP server started hanging after the agent started. The startup check can't catch that. Look at `stuck=`, set `"disabled": true` on it (or fix it) and restart the agent. |
| Nobody gets an answer, every turn ends `error=unknown_model` | `AGY_MODEL` names a model the account no longer offers. Pick one from `agy models` (run as the `agy` user in `agent`), set it in `.env`, then `up -d`. |
| An external MCP server's tools are never used | Look for `mcp server SKIPPED name=<x> … reason=…` from agent start. The server failed its health check and wasn't registered. |
| The bot answers an older question instead of the new one | A compaction ran inside a turn. Ours only runs between turns; `agy`'s own is the 4× backstop. See [replies.md](replies.md#long-conversations-compaction). |
| One chat fails every turn while others work | Its conversation is broken in a way `session_pool.py` (`_BROKEN_RE`) doesn't recognise yet. Reset it (above) and add the error text there. |

## Log lines worth grepping

| Line | Meaning |
|---|---|
| `reply enqueued` | `bot` saw a trigger and queued it |
| `reply start chat_id=… triggers=[…] topics=[…] messages=N session=…` | `worker` starts a turn with N new messages |
| `joined running turn chat_id=… triggers=[…]` | `worker` handed new messages to the turn that was running |
| `media attached … picked=N downloaded=M` | images and files selected / fetched. A file over 20 MB is picked but not downloaded |
| `agent started chat_id=… uid=… mode=new\|resume took=Xs` | the chat's `agy` process came up |
| `agent turn start` / `agent turn steered … at=+Xs` | the turn began / a message joined it |
| `agent step chat_id=… completed\|failed <tool> {params} took=Xs at=+Ys` | one tool call finished |
| `agent turn done chat_id=… outcome=… elapsed=… steered=N tools=[…] context=N session=…` | one line per turn. `context` is the conversation's size in tokens; on failure also `text=`, `stuck=` and `stderr=` |
| `agent compacted chat_id=… from=N took=Xs` | the conversation was compacted after a reply |
| `agent idle stop chat_id=…` | an idle process was stopped; the next turn resumes it |
| `agent start failed … error=… detail=…` | `agy` could not be started or the conversation not opened |
| `conversation lost, starting a new one` | the chat's conversation was missing or broken and is rebuilt from stored messages |
| `chat message sent … topic_id=… ids=[…]` | `mcp` actually sent to Telegram |
| `chat message edited` | an `edit_chat_message` landed |
| `reply sent chat_id=… runs=N sent=M steered=K` | turn over; N things answered with M actions, K of them joined midway |
| `transient failure; retrying once` | upstream 5xx/429 with nothing sent; one retry follows |
| `agy failed after sending; thread left hanging` | something (usually "chờ tí") went out, then the turn failed |
| `agy called no send tool` / `agy failed; thread left silent` | the turn ended but the thread stayed silent |
| `trigger already handed over` | another task's turn already took this message |
| `stale triggers skipped chat_id=… tg_ids=[…] max_age=Ns` | unanswered triggers older than `TRIGGER_MAX_AGE_MINUTES` were read but not answered ([replies.md](replies.md#stale-triggers-are-dropped)) |
| `turn lock heartbeat failed` | `worker` lost Redis for a moment; a second turn may have been refused with `busy` |
| `cleanup done … messages_deleted=N` | hourly retention sweep |
| `scheduled dispatch enqueued=N skipped_late=M` | `beat`'s minute tick found due tasks |
| `post-send count failed` / `post-send store failed` | `mcp`: something reached the chat but the database write failed. The tool still reports success, so nothing is re-sent. After `count failed` the turn may look like nothing went out |
| `memory updated chat_id=… chars=N` | `mcp`: an `update_memory` landed. `N` over 3000 means the tool asked the model to send a tighter version |
| `mcp server ok name=… kind=remote\|local target=… tools=N took=Xs` | agent start: an external MCP server passed its check and is registered. `target=` is the host (never the full URL) or the command. |
| `mcp server SKIPPED name=… reason=…` | agent start: a server failed its check (`no answer within Ns`, `ConnectError`, a 401…). Local servers also include the tail of their stderr. |
| `mcp server disabled name=…` | the entry has `"disabled": true` |
| `mcp servers registered: … prompts=…` | agent start: what `agy` will see, and which servers' `prompt` text goes into replies |
| `mcp_servers.json invalid path=…: <problem>` | agent start: config error, one line per problem; the agent exits 1 |

httpx's own `HTTP Request: …` lines are gone since 2026-10-16 — `httpx` and
`httpx2` are held at WARNING because Bot API URLs carry the token
([security.md](security.md#the-bot-token-and-the-logs)). To watch HTTP traffic
while debugging, lower them locally; never on prod.

## Why didn't the bot answer?

Every turn ends in exactly one of `reply sent`, `agy failed after sending`,
`agy failed; thread left silent` or `agy called no send tool` (worker), and the
`agent turn done` line just before it says why. In the chat, the last three show as a
😴 on the trigger. A 👀 that stays means the turn is still going, or the worker was
killed mid-turn.

| `error=` / `outcome=` | Meaning |
|---|---|
| `timeout` | The turn ran out of `AGY_TIMEOUT_SECONDS` (`limit=`; joined messages extend it). It was cancelled; the conversation goes on. `stuck=` is the step still running. |
| `session_lost` | The conversation is missing or unusable. A new one is started and the messages are answered in it, unless something had been sent already. |
| `start_failed` | `agy` did not come up. `detail=` has the exception. |
| `crash` | The `agy` process died mid-turn; see `stderr=`. |
| `quota` | The account's quota for the model is spent (`Individual quota reached … Resets in …`). Every chat stays silent until the reset. |
| `transient` | Upstream 5xx/429. Retried once if nothing was sent. |
| `unknown_model` | `AGY_MODEL` is not on the account's `agy models` list. Every turn fails until `.env` is fixed. |
| `auth` | The OAuth token is no longer accepted: run `agy` on the host and sign in, then restart `agent`. A newer token file replaces every chat's copy. |
| `agent_lost` | `agent` was restarted or crashed mid-turn. |
| `failed` | Anything else; see `agent prompt failed … detail=` or `text=`. |

To follow a chat, grep its id in both services: `grep "chat_id=-100…"`.

Things learned the hard way:

- **`agy` reports some errors as the model's text** (`⚠ agent executor error: …`) and
  ends the turn normally, with no JSON-RPC error. The agent looks for that text.
- `agy` may put a long shell command **in the background**. In ACP mode the turn stays
  open until it is done, and a cancel stops it too.
- In the worker, Celery's log formatter **drops `extra=`**. Put values in the message
  (`logger.info("… x=%s", x)`), or they never reach the log.

### Reading logs from before the last deploy

With `LOG_DRIVER=journald` (VPS), logs outlive the container:

```bash
journalctl -t telegram_agy-agent-1 --since "2 days ago" | grep "agent turn done"
```

With the default `json-file`, `docker compose logs` only shows the current
container — a deploy recreates it and the old logs are gone.

journald does not keep them forever either. On the VPS the journal sits at its
1 GB cap, and on 2026-12-18 it went back only about 8 days (to 2026-12-10). Most
of that is beat and worker logging every minute that `dispatch_scheduled` was sent
and succeeded. For anything older, the database is the record: `messages` (with
`is_bot_self`) shows what the bot actually posted, and `scheduled_tasks.last_run_at`
shows when a task was dispatched.
