# Running and troubleshooting

## Commands

```bash
make dev        # build + start the whole dev stack (hot-reload)
make logs       # tail everything
make ps         # service status
make shell      # bash in the worker container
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
one; `docker compose -f docker-compose.yml up -d --force-recreate --no-deps bot
worker beat mcp` fixed it. The cause is unknown.

Two traps, both of which look like "my change did nothing":

- **Only `bot` and `mcp` hot-reload.** They run under `watchfiles`; `worker` and
  `beat` do not. After editing anything the worker runs — `runner.py`,
  `prompt_builder.py`, `persona.py`, `agy_client_impl.py`, the repositories — run
  `docker compose -f docker-compose.dev.yml restart worker`.
- **Config changes need containers recreated**, not restarted:
  `docker compose ... up -d`. `docker restart` does **not** re-read `env_file`.

When a test result looks like the old behaviour, check these before debugging the
code.

## Upgrading `agy`

`agy` lives in the image, not on the host: `Dockerfile` / `Dockerfile.dev` run the
installer in a layer that Docker caches forever. To get a newer CLI, bump
`ARG AGY_CLI_REFRESH` (any new value; use the date) in **both** Dockerfiles, then
`git pull && make prod`. Check with
`docker compose -f docker-compose.yml exec -u agy worker agy --version`.

After an upgrade, re-run `agy models` the same way: the model list is per account
and can change with the CLI (Argon disappeared this way, see
[model-routing.md](model-routing.md)). The OAuth token is bind-mounted from the
host, so an upgrade does not need a new sign-in.

## Troubleshooting

| Symptom | Cause |
|---|---|
| `agy` result has `"status":"CANCELED"` and a non-empty `denied_actions` | `--dangerously-skip-permissions` is missing from the `agy` invocation. |
| MCP calls fail with `421 Misdirected Request` | `TransportSecuritySettings.allowed_hosts` doesn't list `mcp` / `mcp:*`. |
| MCP server raises `RuntimeError: Task group is not initialized` | The Starlette app isn't running `mcp.session_manager.run()` in its lifespan. Use the app returned by `streamable_http_app()` directly. |
| `bot` container exits immediately | `TELEGRAM_BOT_TOKEN` empty/wrong, or a migration error — check the log. |
| Bot said "chờ tí" / "để tui lo" and then nothing | The run timed out after sending the placeholder: `agy failed after sending … error=print_timeout` or `background_timeout`. `stuck=` names the step it was on. |
| Trigger handled (`reply sent` / `agy_ok`) but nothing in the chat | `agy` answered in plain text instead of calling `send_chat_message`. Look for `agy called no send tool`. By design there is no fallback; tighten the persona/prompt. |
| `send_chat_message` fails with a Telegram error | The `mcp` service is missing `TELEGRAM_BOT_TOKEN`, or the bot was removed from the chat. |
| A file or message is sent 2–4 times | Something after the send raised, so MCP marked the tool failed and `agy` retried. Post-effect code must never raise — see [mcp-tools.md](mcp-tools.md). |
| `DetachedInstanceError` | An ORM attribute was read after its UoW block closed. Copy primitives out inside the block — see [architecture.md](architecture.md). |
| Bot ignores messages in a group | It only answers on @-mention or a reply to itself. Not a bug — see [replies.md](replies.md). |
| DB errors on first boot | Run `make migrate` once. |
| `worker` restarts in a loop right after start; log says `mcp_servers.json invalid` | A mistake in `config/mcp_servers.json`. The worker refuses to start on purpose. Every problem is logged on its own line. Fix the file, then `restart worker`. See [external-mcp-servers.md](external-mcp-servers.md). |
| Suddenly **every** reply ends `outcome=print_timeout` with `stuck=… call_mcp_tool … "ServerName": "<x>"` | External MCP server `<x>` started hanging after the worker started. The startup check can't catch that. Set `"disabled": true` on it (or fix it) and restart the worker. |
| A scheduled task never posts, or complex questions get no answer, while plain chat works | `AGY_MODEL_COMPLEX` names a model the account no longer offers. Look for `outcome=unknown_model` (or, before 2026-12-18, `outcome=nonzero … invalid model selection`). Pick one from `agy models` (run as the `agy` user in the worker), set it in `.env`, then `up -d`. Since the fix these runs fall back to `AGY_MODEL`, so the symptom is answers that are thinner than expected, not silence. |
| An external MCP server's tools are never used | Look for `mcp server SKIPPED name=<x> … reason=…` from worker start. The server failed its health check and wasn't registered. |

## Log lines worth grepping

| Line | Meaning |
|---|---|
| `reply enqueued` | `bot` saw a trigger and queued it |
| `media attached … picked=N downloaded=M files=F` | images and files selected / fetched for this run; `F` = non-image documents among them (fetched or not). A file over 20 MB is picked but not downloaded |
| `chat message sent … ids=[…]` | `mcp` actually sent to Telegram |
| `chat message edited` | an `edit_chat_message` landed |
| `reply sent … pending=N sent=M` | run finished; N triggers answered with M actions |
| `reply start thread_id=… pending=N trigger_tg_ids=[…] … prompt_chars=N` | a locked run is about to call `agy` |
| `model routed thread_id=… model=… by=jev\|off\|timeout\|http_<status>\|http_error\|bad_answer p_complex=… confidence=… timeout=Ns router_ms=… jev=… jev_id=gen-dec-… context_lines=N asks=[…]` | which model this run uses and why, one per run. `by=jev` is Jev's pick; anything else fell back to `AGY_MODEL`. `asks=` is the message text Jev judged. See [model-routing.md](model-routing.md#judging-the-picks). |
| `model router http error … status=… body=…` / `model router request failed` / `model router bad answer` | the Jev call failed; the run continues on `AGY_MODEL`. `status=401`: bad `OPENROUTER_API_KEY`. `402`: OpenRouter credits ran out. |
| `agy start thread_id=… model=… timeout=Ns` | the `agy` subprocess is launching |
| `agy step thread_id=… #i DONE tool:<name> {params} took=Xs at=+Ys` | one step finished (model turns log as `agent_response … tokens=N`) |
| `agy run finished thread_id=… outcome=ok\|print_timeout\|background_timeout\|timeout\|model_error\|unknown_model\|quota\|transient\|nonzero\|no_result\|unsuccessful …` | one line per `agy` run: wall time, tools used, tokens, `conversation_id`; on failure also `stuck=` and `stderr=` |
| `agy transient failure; retrying once` | upstream 5xx/429 with nothing sent; one retry follows |
| `agy falling back thread_id=… reason=quota\|model_error\|unknown_model\|print_timeout\|timeout from=<complex> to=<default> budget=Ns` | The routed complex model failed before sending anything, and the run is redone once on `AGY_MODEL` (its lines carry `fallback=1`). If you see `reason=quota` on every complex run, the quota is out; `stderr=` on the line before says when it resets. `reason=model_error` comes right after an `agy step … error_message` line with no tokens before it: the complex model was failing upstream and was killed at that point. |
| `agy failed after sending; thread left hanging` | something (usually "chờ tí") went out, then the run failed |
| `agy called no send tool` / `agy failed; thread left silent` | run finished but the thread stayed silent |
| `trigger already covered` | a sibling task correctly no-op'd after batching |
| `stale triggers skipped thread_id=… tg_ids=[…] max_age=Ns` | unanswered triggers older than `TRIGGER_MAX_AGE_MINUTES` were dropped from the batch instead of being answered late ([replies.md](replies.md#stale-triggers-are-dropped)). They carry a 😴 from the run that failed on them |
| `cleanup done … messages_deleted=N` | hourly retention sweep |
| `scheduled dispatch enqueued=N skipped_late=M` | `beat`'s minute tick found due tasks |
| `post-send count failed` / `post-send store failed` | `mcp`: something reached the chat but the database write failed. The tool still reports success, so nothing is re-sent. After `count failed` the worker may think nothing went out |
| `memory updated chat_id=… chars=N` | `mcp`: an `update_memory` landed. `N` over 3000 means the tool asked the model to send a tighter version |
| `mcp server ok name=… kind=remote\|local target=… tools=N took=Xs` | worker start: an external MCP server passed its check and is registered. `target=` is the host (never the full URL) or the command. |
| `mcp server SKIPPED name=… reason=…` | worker start: a server failed its check (`no answer within Ns`, `ConnectError`, a 401…). Local servers also include the tail of their stderr. |
| `mcp server disabled name=…` | the entry has `"disabled": true` |
| `mcp servers registered: memory, … prompts=…` | worker start: what `agy` will see, and which servers' `prompt` text goes into replies |
| `mcp_servers.json invalid path=…: <problem>` | worker start: config error, one line per problem; the worker exits 1 |

httpx's own `HTTP Request: …` lines are gone since 2026-10-16 — `httpx` and
`httpx2` are held at WARNING because Bot API URLs carry the token
([security.md](security.md#the-bot-token-and-the-logs)). To watch HTTP traffic
while debugging, lower them locally; never on prod.

## Why didn't the bot answer?

Every run ends in exactly one of `reply sent`, `agy failed after sending`,
`agy failed; thread left silent` or `agy called no send tool`, and the
`agy run finished` line just before it says why. In the chat, the last three show
as a 😴 on the trigger (`REACTION_FAILED`). A 👀 that stays means the run is still
going, or the worker died mid-run.

| `outcome=` | Meaning |
|---|---|
| `print_timeout` | `agy` hit `--print-timeout` (`AGY_TIMEOUT_SECONDS`, or `AGY_TIMEOUT_SECONDS_COMPLEX` on a complex run; `limit=` says which). `stuck=` is the step still running — e.g. `tool:run_command {"CommandLine":"curl …"}`. |
| `model_error` | Only on the complex model (it runs with `bail_on_error`). Its first output was an `error_message` step, before any tokens or tools, so the worker killed `agy` at once instead of waiting for `--print-timeout`. A fallback to `AGY_MODEL` follows. |
| `background_timeout` | `agy` put a command in the background, ended its turn, waited for it up to the limit, then killed it. `stuck=` shows the command. |
| `timeout` | Our backstop (timeout + 30s) fired: `agy` itself didn't stop. |
| `unknown_model` | `agy` exited at once with `invalid model selection … not recognized as a known model`: the `--model` name is not on the account's `agy models` list (withdrawn, as Argon was around 2026-12-01, or misspelt). On the complex model the run falls back to `AGY_MODEL`; on `AGY_MODEL` itself every run fails until `.env` is fixed. |
| `quota` | The model's account quota is spent (`Individual quota reached … Resets in …`). On the complex model the run falls back once to `AGY_MODEL`; on `AGY_MODEL` itself the thread stays silent until the reset. |
| `transient` | Upstream 5xx/429 (Gemini `UNAVAILABLE` seen in prod). Retried once if nothing was sent. |
| `nonzero` | `agy` crashed; see `stderr=`. |
| `no_result` / `unsuccessful` | No `result` event, or `status != SUCCESS` / `denied_actions`. |

To see a whole run, grep its thread: `grep "thread_id=119"`. The
`conversation_id` identifies it on the `agy` side.

Things learned the hard way (agy 1.2.9):

- **A print timeout is reported as success**: exit 0, `status: "SUCCESS"`, empty
  response. The only signal is `[agy] print timeout after …` on stderr. The worker
  used to throw stderr away on exit 0, so timeouts surfaced as `agy called no send
  tool` — or, if "chờ tí" had gone out, as `reply sent`.
- `agy` may put a long shell command **in the background** — even when told to
  run it in the foreground — end its turn ("started it, will report back"), wait
  for it up to the print timeout, then kill it, still reporting SUCCESS. The
  only trace is `terminating N background task(s) on exit` on stderr; the worker
  turns that into `outcome=background_timeout`.
- `duration_seconds` in `agy`'s result is not wall time; `elapsed=` is ours.
- `--log-file` is language-server noise with no tool trace; the step trace comes
  from `--output-format stream-json`.
- In the worker, Celery's log formatter **drops `extra=`**. Put values in the
  message (`logger.info("… x=%s", x)`), or they never reach the log.

### Reading logs from before the last deploy

With `LOG_DRIVER=journald` (VPS), logs outlive the container:

```bash
journalctl -t telegram_agy-worker-1 --since "2 days ago" | grep "agy run finished"
```

With the default `json-file`, `docker compose logs` only shows the current
container — a deploy recreates it and the old logs are gone.

journald does not keep them forever either. On the VPS the journal sits at its
1 GB cap, and on 2026-12-18 it went back only about 8 days (to 2026-12-10). Most
of that is beat and worker logging every minute that `dispatch_scheduled` was sent
and succeeded. For anything older, the database is the record: `messages` (with
`is_bot_self`) shows what the bot actually posted, and `scheduled_tasks.last_run_at`
shows when a task was dispatched.
