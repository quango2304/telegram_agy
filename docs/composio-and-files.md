# External tools and sending files

## Sending a file to the chat

To hand a file back to the user, `agy` writes it into the chat's own
directory, **`/outbox/<uid>`**, in a volume mounted in both `agent` and `mcp`, and
calls the **`send_chat_file`** MCP tool.

- Paths outside the calling chat's directory are rejected. `mcp` runs as root and
  could read every chat's.
- Files over `TELEGRAM_MAX_FILE_MB` (default 50, the Bot API `send_document`
  ceiling) are rejected.
- The file is deleted after sending.

## Composio (optional)

Set **`COMPOSIO_API_KEY`** to a `uak_…` Composio *user* API key and the `agent`
service logs the `composio` CLI in at start. Every chat's home gets a copy of that
login. `agy` then shells out to `composio search|execute`
**only when a message needs it** — so ordinary replies still cost their usual
tokens, not the ~40k an always-on Composio MCP server would add to every prompt.

Whatever apps you connected in that Composio account (Google Drive, Gmail, …)
become available.

Get the key by running `composio login` once anywhere and copying the `api_key`
field from `~/.composio/user_data.json`. **`ak_` / `ck_` keys do not work** — it
must be a `uak_` user key.

### Notes

- **Use a `-medium` or `-high` model** (the default `gemini-4-hydrogen-medium`
  is fine) when Composio is on. `-low` is fast but drops multi-step tool tasks
  too often. Expect 40–180s for a
  search-download-send reply.
- Typical flow: *"find X in my Drive and send it"* → `composio search` →
  `composio execute GOOGLEDRIVE_DOWNLOAD_FILE` → `curl` the returned URL into
  the outbox → `send_chat_file`.
- The other way round: *"up file này lên drive"* replied onto (or a few messages
  after) a file in the chat → the worker has already downloaded it into the
  workdir as `./file_<id>.<ext>` → `composio execute GOOGLEDRIVE_UPLOAD_FILE`
  with the original name. Files over 20 MB can't be fetched from Telegram at
  all. See [media.md](media.md#files-epub-pdf-zip).
- `GOOGLEDRIVE_UPLOAD_FILE` (checked against its `--get-schema`, 2026-10-20)
  takes a local **path**, names the Drive file after that path's basename, and
  caps at **5 MB** — most books are bigger. So the prompt tells `agy` to `cp` the
  workdir copy to its original name first, and the Composio paragraph in
  `persona.py` points it at `GOOGLEDRIVE_RESUMABLE_UPLOAD` (name and folder in
  `metadata`) above 5 MB. Without those two hints it uploaded `file_<id>.epub`
  or failed on size and went searching.
- `agy` runs `--dangerously-skip-permissions`, so it will invoke any connected
  Composio tool with no approval. **Anyone who can message the bot can act on those
  accounts** — only enable on a private / trusted deployment. See
  [security.md](security.md).
- To add a regular MCP server instead (a few tools, always in the prompt), use
  [external-mcp-servers.md](external-mcp-servers.md).
- A `composio` run that wedges is stopped when the turn times out: the turn is
  cancelled, and if that doesn't help within 15s, every process of that chat is
  killed.
