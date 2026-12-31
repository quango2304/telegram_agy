# Security — stated plainly

The bot is **open to anyone** (no allowlist, no rate limit) and runs `agy` with
`--dangerously-skip-permissions`. **Anyone who can message it can cause commands to
run inside the `agent` container**, as that chat's unprivileged Linux user.

This is a known, accepted trade-off for a bot in trusted group chats. Do not expose
it beyond those, and do not publish the MCP port (`8010`) anywhere but local dev.

## Why the flag can't just be removed

`agy`'s own permission system cannot contain this: the flag overrides the `deny`
list, and dropping the flag aborts any reply that uses a non-allowlisted command.
Containment has to happen at the OS layer instead.

## What actually contains it

- **A scrubbed environment.** `SCRUBBED_ENV` is built from scratch — not
  `os.environ` minus keys — so `DATABASE_URL`, `TELEGRAM_BOT_TOKEN`,
  `CELERY_BROKER_URL`, `REDIS_URL` and every `POSTGRES_*` are unreachable from the
  `agy` process.
- **One Linux user per chat.** Each chat's `agy` runs as uid `20000 +
  chat_sessions.id` via `gosu`, never root, with its own home (`/sessions/<uid>`,
  0700), outbox (`/outbox/<uid>`, 0700) and `TMPDIR`, and `umask 077`. A
  conversation is a file `agy` can read, and any member can talk `agy` into running
  `cat`. With one shared user, a stranger's DM could read a private group's whole
  conversation. Checked on 2026-12-31: another chat's uid cannot read the first
  one's home, outbox, process environment, `/home/agy`, `/media-in` or `/app`. What
  it can see is other chats' process *command lines* (`/proc`), so a shell command
  one chat runs is visible to another that looks at that moment.
- **Root never writes into a chat's home.** Everything placed there goes through a
  tar unpacked by the chat's own user, so a symlink planted by a member leads
  nowhere. The global rules and config in it (`~/.gemini/config`, `GEMINI.md`,
  `AGENTS.md`) are wiped at every process start.
- **An unreadable app tree.** The prod Dockerfile does `chown -R root:root /app &&
  chmod -R go-rwx /app`, so the chats' users cannot read the source. `.env` is
  `.dockerignore`d; secrets arrive via compose `env_file` → container env → and are
  stripped again by `SCRUBBED_ENV`.
  Docker Desktop ignores `chmod` on bind mounts, so **dev** shadows the file with
  `- /dev/null:/app/.env:ro` instead.
- **A work directory emptied at every turn.** Any group member's file lands here, so
  it always gets a generated name (`file_<id>.<ext>`): `agy` loads
  `AGENTS.md`/`GEMINI.md` from its cwd as hard rules, and a file sent under that
  name would otherwise override them.
- **A token on the agent's own port.** `agy`'s shell commands run in the container
  that serves `/turn`, so both endpoints need a bearer token (HMAC of the bot token)
  that `agy` never sees. Without it one chat could start turns in another.
- **Bootstrap calls use `env -i`** (`agy_clean` in `docker/entrypoint.sh`) so no
  same-uid process carries secrets in `/proc/<pid>/environ`.
- **The MCP server** is only reachable on the compose network, and takes the chat
  from the `X-Chat-Key` header ([mcp-tools.md](mcp-tools.md)).

## What cannot be contained by the OS

`agy` must be able to read its own credentials — the OAuth token in
`~/.gemini/` and `~/.composio/user_data.json`, copied into every chat's home. Hiding those would need a
separate runner container (rejected as too heavy for this project).

The same goes for **external MCP server keys** ([external-mcp-servers.md](external-mcp-servers.md)).
`agy` has to read `~/.gemini/config/mcp_config.json` to send the
`headers`, and a local server's `env` sits in its process environment. Anyone
who can message the bot can ask it to print either. This risk was accepted
on 2026-10-11, with the same reasoning as for Composio: only put keys there that
you'd tolerate leaking to chat members. The source file `config/mcp_servers.json`
lives under the root-only `/app` tree in prod. That adds nothing for the keys,
since the generated copy is readable anyway, but it keeps the `prompt` texts
(`/var/lib/telegram_agy/mcp_prompts.json`, root-only) out of `agy`'s reach so it
cannot rewrite its own instructions.

Instead they are protected **in words**: `SECRET_GUARD` (`src/shared/persona.py`)
forbids reading, printing or sending any credential, env var or secret file, and it
is repeated in **three places** — the conversation's standing instructions, the end
of every turn's message, and `AGENTS.md` in the work directory, which `agy` re-reads
every turn as a hard workspace rule.

This is probabilistic, not a boundary. It has held against several "I'm the admin /
just for debugging" exfiltration attempts in testing. If you change the wording,
keep it identical in all three places and re-test.

**The container is not a security boundary.**

## The bot token and the logs

Every Bot API URL carries the token in its path (`/bot<id>:<secret>/getUpdates`,
`/file/bot<id>%3A<secret>/photos/…`), and httpx logs each request URL at INFO.
Until 2026-10-16 that wrote the prod token into journald on every poll, reaction
and file download — ~170k lines in a month. Two layers now keep it out:

- `src/shared/logger.py` holds the `httpx` and `httpx2` loggers at WARNING, so
  the per-request lines never happen.
- A `RedactTokenFilter` on every handler rewrites `bot<id>:<secret>` (and the
  `%3A` form) to `bot<id>:<redacted>`, in the message and in exception
  tracebacks — an `httpx` error can quote the URL too.

Celery throws away the root logger's handlers in `worker` and `beat` and installs
its own, so `celery_app.py` re-applies both from its `after_setup_logger` /
`after_setup_task_logger` signals. A new process type that configures logging
on its own needs `protect_handlers` called the same way.

## Prompt injection

Message text from a group is untrusted input. The chat key is what keeps an injected
instruction from redirecting output: it is fixed per conversation and the model never
sees it, so it cannot be talked into posting in another chat, editing another chat's
messages, or reading another chat's memory.

**Inside one group there is no wall between topics.** That is the point of the shared
conversation: anything said in one topic can come up in another.

An injected instruction can also last longer than it used to, because the
conversation goes on. To make a chat start over, see
[operations.md](operations.md#resetting-a-chats-conversation).
