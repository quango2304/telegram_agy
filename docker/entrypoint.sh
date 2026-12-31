#!/usr/bin/env bash
set -euo pipefail

# Run a command as `agy` with a scrubbed environment. The container env carries
# every secret (compose env_file); a bootstrap process that keeps it would, for
# its lifetime, expose all of it via /proc/<pid>/environ to a same-uid process.
# Mirrors SCRUBBED_ENV in src/infrastructure/agy/runtime_env.py.
agy_clean() {
  gosu agy env -i \
    HOME=/home/agy PATH=/usr/local/bin:/usr/bin:/bin USER=agy \
    LANG=C.UTF-8 TERM=dumb "$@"
}

# /home/agy is the template every chat's home is filled from (session_pool.py):
# the OAuth token bind-mounted from the host, the external MCP config, the
# Composio login. On native Linux the token keeps the host uid (often root), so
# hand the whole HOME to `agy`, and close it to the chats' own users.
chown -R agy:agy /home/agy 2>/dev/null || true
chmod 700 /home/agy

# Keep the app tree unreadable to the unprivileged `agy` user: source, the
# alembic config, and any stray secret file. Root (this process and every
# long-running service) owns it and keeps full access. Enforced by the kernel on
# a native-Linux host (incl. the prod VPS, where the prod Dockerfile already
# baked this in); best-effort on Docker Desktop bind mounts, which don't honour
# POSIX perms — there the .env itself is shadowed by compose instead.
chmod -R go-rwx /app/src /app/migrations /app/config 2>/dev/null || true
chmod go-rwx /app/.env /app/alembic.ini /app/pyproject.toml 2>/dev/null || true

# Volumes shared between services. Each chat gets its own directory in /outbox
# and /sessions, owned by its uid; 711 lets it reach that one without listing
# the others. /media-in is only for root (worker writes, agent copies).
mkdir -p /outbox /sessions /media-in
chown root:root /outbox /sessions /media-in
chmod 711 /outbox /sessions
chmod 700 /media-in

if [ -n "${AGY_MCP_SERVERS_FILE:-}" ]; then
  # Agent only (compose sets AGY_MCP_SERVERS_FILE there). Validates
  # config/mcp_servers.json, health-checks each server, and rewrites
  # /home/agy/.gemini/config/mcp_config.json from scratch with the servers that
  # answered. A malformed file exits 1 here and stops the agent
  # ON PURPOSE (set -e). See docs/external-mcp-servers.md.
  /app/.venv/bin/python -m src.entrypoints.agy_mcp_setup
fi

# Optional: log the Composio CLI in so agy can shell out to `composio search |
# execute` on demand (lazy — no per-prompt token cost). Enabled by the presence
# of COMPOSIO_API_KEY, which must be a `uak_...` user API key (run `composio
# login` once and copy ~/.composio/user_data.json's api_key). Best-effort.
# Agent only, where agy runs. Key is passed as an arg (not the env) and scrubbed
# from the child's environ.
if [ -n "${AGY_MCP_SERVERS_FILE:-}" ] && [ -n "${COMPOSIO_API_KEY:-}" ]; then
  if agy_clean composio login --user-api-key "${COMPOSIO_API_KEY}" \
       --no-skill-install -y >/dev/null 2>&1; then
    echo "[entrypoint] Composio CLI logged in"
  else
    echo "[entrypoint] WARN: composio login failed — check COMPOSIO_API_KEY is a uak_ key"
  fi
fi

exec "$@"
