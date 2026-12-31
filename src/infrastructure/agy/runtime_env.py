"""The scrubbed environment everything ``agy`` runs in."""

from __future__ import annotations

import shutil

# Resolved from the parent's PATH (SCRUBBED_ENV's PATH is intentionally narrow
# and does not include /usr/sbin where the gosu package lands).
GOSU = shutil.which("gosu") or "/usr/sbin/gosu"

# Built from scratch — NOT os.environ minus keys. agy runs with
# --dangerously-skip-permissions, so any group member's text can become a shell
# command; DATABASE_URL / TELEGRAM_BOT_TOKEN / REDIS_URL / POSTGRES_* must be
# unreachable from that process.
SCRUBBED_ENV = {
    "HOME": "/home/agy",
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "USER": "agy",
    "LANG": "C.UTF-8",
    "TERM": "dumb",
}
