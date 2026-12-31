"""One long-lived ``agy acp`` process per chat, each as its own Linux user.

A chat's conversation is agy's own files under ``<sessions_dir>/<uid>``, a home
directory only that chat's uid can enter. The process stays up between turns, so
a reply skips agy's startup, and is stopped after ``agy_idle_seconds``; the next
turn resumes the conversation from disk.

Chats need separate uids because agy runs any shell command a member talks it
into: with one shared user, a stranger's DM could read a group's conversation.

Everything placed in a chat's home is written *by that uid* (a tar piped into
``tar -x``). Root never writes there, so a planted symlink leads nowhere.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import pwd
import re
import signal
import subprocess
import tarfile
import tempfile
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src.infrastructure.agy.acp import AcpClosed, AcpConnection, AcpError
from src.infrastructure.agy.runtime_env import GOSU, SCRUBBED_ENV
from src.infrastructure.agy.turn import TurnRequest, TurnResult
from src.infrastructure.config import Settings
from src.shared.logger import get_logger

logger = get_logger(__name__)

_TOKEN = ".gemini/antigravity-cli/antigravity-oauth-token"
_MCP_CONFIG = ".gemini/config/mcp_config.json"
_COMPOSIO = ".composio"

_USERADD_LOCK = threading.Lock()
_CANCEL_GRACE_SECONDS = 15
_REAP_EVERY_SECONDS = 30
_PARAM_LOG_CHARS = 200

_QUOTA_RE = re.compile(r"\bquota\b", re.IGNORECASE)
_TRANSIENT_RE = re.compile(
    r"UNAVAILABLE|RESOURCE_EXHAUSTED|\b(?:429|500|502|503|504)\b|overloaded", re.IGNORECASE
)
_UNKNOWN_MODEL_RE = re.compile(r"unknown model|invalid model|not recognized", re.IGNORECASE)
_AUTH_RE = re.compile(r"auth|sign.?in|log.?in|credential", re.IGNORECASE)
# agy reports some failures as the model's text and still ends the turn normally.
_ERROR_TEXT = "agent executor error"
# The conversation itself is the problem: every later turn would fail the same
# way, so it has to be replaced. Seen when compaction failed (2026-12-31).
_BROKEN_RE = re.compile(r"summariz|trajectory|context|token", re.IGNORECASE)
# Our own tools, by what they mean for "has the chat been told?". Any other tool
# is work whose result somebody is waiting for.
_OWN_TOOL_RE = re.compile(r"\bmcp_memory_(\w+)")
_REPORTS = {"send_chat_message", "send_chat_file", "send_chat_sticker", "send_chat_poll"}
_NEUTRAL = {
    "react_to_message",
    "edit_chat_message",
    "delete_chat_message",
    "update_memory",
    "list_topics",
    "list_stickers",
}
_REPORT_SECONDS = 60
_REPORT_PROMPT = (
    "[Hệ thống nhắc, không phải tin của ai trong nhóm] Bạn vừa kết thúc lượt mà sau khi làm "
    "việc xong chưa gửi gì vào nhóm. Chữ bạn viết ngoài tool KHÔNG ai thấy. Còn câu trả lời "
    "hay kết quả nào chưa nhắn thì gọi `send_chat_message` gửi NGAY, đúng topic, đúng tin đang "
    "trả lời; đừng làm lại việc, đừng nhắc tới lời nhắc này. Nếu đã nhắn đủ rồi, hoặc cố ý "
    "không nhắn (vd lịch hẹn dặn chỉ báo khi có chuyện), thì dừng luôn, đừng gửi gì thêm."
)
_LOST_RE = re.compile(r"failed to read session|not found|trajectory", re.IGNORECASE)


@dataclass
class _Turn:
    label: str
    deadline: float
    hard_deadline: float
    limit_s: int
    started: float = field(default_factory=time.monotonic)
    prompts: list[asyncio.Future[dict[str, Any]]] = field(default_factory=list)
    steered: list[int] = field(default_factory=list)
    closing: bool = False
    tools: dict[str, tuple[str, float]] = field(default_factory=dict)  # still running
    used: list[str] = field(default_factory=list)
    said: str = ""  # text outside tool calls, which nobody in the chat sees
    # Work was done, or nothing at all, since the chat was last told something.
    unreported: bool = True
    worked: bool = False
    reminded: bool = False


def classify(message: str) -> str:
    """Which :class:`TurnResult` error an agy error text stands for. Pure."""
    # Quota first: it arrives as a 429, which would also read as transient.
    for error, pattern in (
        ("quota", _QUOTA_RE),
        ("unknown_model", _UNKNOWN_MODEL_RE),
        ("transient", _TRANSIENT_RE),
        ("auth", _AUTH_RE),
    ):
        if pattern.search(message):
            return error
    return "failed"


def _short(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str) if value else ""
    return text if len(text) <= _PARAM_LOG_CHARS else text[:_PARAM_LOG_CHARS] + "…"


def _kill_uid(uid: int) -> None:
    """Everything the chat left running, including what escaped the group."""
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            with contextlib.suppress(OSError):
                if os.stat(f"/proc/{entry}").st_uid == uid:
                    os.kill(int(entry), signal.SIGKILL)


class ChatAgent:
    def __init__(self, settings: Settings, chat_id: int, slot: int) -> None:
        self._s = settings
        self.chat_id = chat_id
        self.uid = settings.chat_uid(slot)
        self.home = os.path.join(settings.sessions_dir, str(self.uid))
        self.workdir = os.path.join(self.home, "work")
        self._conn: AcpConnection | None = None
        self._session_id: str | None = None
        self._turn: _Turn | None = None
        self._ready = asyncio.Event()
        # Starting and idle-stopping exclude each other: the stop kills every
        # process of the uid, which must not catch one just started.
        self._process_lock = asyncio.Lock()
        self.last_used = time.monotonic()
        self._context = 0  # tokens, as of agy's last report
        self._idle_text = ""  # what agy says outside a turn (compaction)
        self._compaction: asyncio.Task[None] | None = None

    @property
    def busy(self) -> bool:
        return self._turn is not None

    @property
    def running(self) -> bool:
        return self._conn is not None and not self._conn.closed

    # ---- process ---------------------------------------------------------

    def _env(self) -> dict[str, str]:
        return SCRUBBED_ENV | {
            "HOME": self.home,
            "USER": f"chat{self.uid}",
            "TMPDIR": os.path.join(self.home, "tmp"),
            "AGY_OUTBOX": self._s.chat_outbox(self.uid),
            # Only a backstop for a turn that grows huge by itself. agy compacts
            # before the model has read the new prompt and summarises that away
            # too: it then answered an older question instead (2026-12-31).
            "AGY_CLI_AUTO_COMPACT_OVERRIDE": str(4 * self._s.agy_compact_tokens),
        }

    async def _as_chat(self, script: str, stdin: Any = None) -> None:
        proc = await asyncio.create_subprocess_exec(
            GOSU,
            f"{self.uid}:{self.uid}",
            "sh",
            "-c",
            script,
            cwd="/",
            env=self._env(),
            stdin=stdin if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            umask=0o077,
        )
        _, err = await proc.communicate()
        if proc.returncode:
            raise RuntimeError(f"home setup failed: {err.decode(errors='replace')[-300:]}")

    async def _unpack(
        self, files: Sequence[tuple[str, Path | bytes]], *, into: str, before: str = ":"
    ) -> None:
        """Write ``files`` (name, source) into a directory as the chat's user."""

        def build() -> Any:
            tmp = tempfile.TemporaryFile()  # noqa: SIM115 — closed by the caller
            with tarfile.open(fileobj=tmp, mode="w") as tar:
                for name, source in files:
                    info = tarfile.TarInfo(name)
                    info.mode = 0o600
                    if isinstance(source, bytes):
                        info.size = len(source)
                        tar.addfile(info, io.BytesIO(source))
                    else:
                        info.size = source.stat().st_size
                        info.mtime = int(source.stat().st_mtime)
                        with source.open("rb") as fh:
                            tar.addfile(info, fh)
            tmp.seek(0)
            return tmp

        tmp = await asyncio.to_thread(build)
        with tmp:
            await self._as_chat(
                f"set -e; {before}; mkdir -p '{into}'; "
                f"tar -x --no-same-owner --unlink-first -C '{into}'",
                stdin=tmp,
            )

    def _seed_files(self) -> list[tuple[str, Path | bytes]]:
        """agy's login, external MCP servers and Composio login, as the
        entrypoint set them up in the template home."""
        template = Path(pwd.getpwnam(self._s.agy_user).pw_dir)
        out: list[tuple[str, Path | bytes]] = []
        # Google refresh tokens don't rotate, so each chat refreshes its own
        # copy. Overwrite it only after a newer sign-in on the host.
        token, mine = template / _TOKEN, Path(self.home) / _TOKEN
        if not mine.is_file() or token.stat().st_mtime > mine.lstat().st_mtime:
            out.append((_TOKEN, token))
        if (template / _MCP_CONFIG).is_file():
            out.append((_MCP_CONFIG, template / _MCP_CONFIG))
        composio = template / _COMPOSIO
        if composio.is_dir():
            out += [
                (f"{_COMPOSIO}/{p.name}", p)
                for p in composio.iterdir()
                if p.is_file() and not p.is_symlink() and p.stat().st_size < 1_000_000
            ]
        return out

    def _make_user(self) -> None:
        name = f"chat{self.uid}"
        try:
            pwd.getpwuid(self.uid)
        except KeyError:
            # Some tools (node's os.userInfo) refuse a uid without an entry.
            cmd = ["useradd", "-M", "-U", "-u", str(self.uid), "-d", self.home]
            with _USERADD_LOCK:  # it refuses to run twice at once
                subprocess.run([*cmd, "-s", "/bin/bash", name], check=True, capture_output=True)
        os.makedirs(self._s.sessions_dir, exist_ok=True)
        os.chmod(self._s.sessions_dir, 0o711)
        for path in (self.home, self._s.chat_outbox(self.uid)):
            if not os.path.isdir(path):
                os.mkdir(path, 0o700)
                os.chown(path, self.uid, self.uid)

    async def _start(self, req: TurnRequest) -> None:
        await self.stop()
        began = time.monotonic()
        await asyncio.to_thread(self._make_user)
        seed = await asyncio.to_thread(self._seed_files)
        # Global rules and config are rebuilt, so nothing a member got planted
        # there outlives the process.
        await self._unpack(
            seed,
            into=self.home,
            before=(
                'cd "$HOME"; rm -rf .gemini/config .gemini/GEMINI.md .gemini/AGENTS.md tmp; '
                "mkdir -p tmp work"
            ),
        )
        conn = AcpConnection(self._on_update)
        self._conn = conn
        cmd = [
            GOSU, f"{self.uid}:{self.uid}",
            self._s.agy_binary, "acp", "--dangerously-skip-permissions",
        ]  # fmt: skip
        await conn.start(cmd, cwd=self.workdir, env=self._env())
        params: dict[str, Any] = {
            "cwd": self.workdir,
            "mcpServers": [
                {
                    "type": "http",
                    "name": "memory",
                    "url": self._s.agy_mcp_url,
                    "headers": [{"name": "X-Chat-Key", "value": req.mcp_key}],
                }
            ],
        }
        # Without eager, agy has to read a schema file before its first call.
        meta: dict[str, Any] = {"eagerMcpServers": ["memory"]}
        if req.instructions:
            meta["systemPrompt"] = {"append": req.instructions}
        params["_meta"] = {"antigravity": meta}
        if req.session_id is None:
            opened = await conn.call("session/new", params, limit_s=90)
            self._session_id = str(opened["sessionId"])
        else:
            await conn.call("session/resume", params | {"sessionId": req.session_id}, limit_s=90)
            self._session_id = req.session_id
        await conn.call(
            "session/set_model",
            {"sessionId": self._session_id, "modelId": self._s.agy_model},
            limit_s=30,
        )
        logger.info(
            "agent started chat_id=%s uid=%s session=%s mode=%s model=%s took=%.1fs",
            self.chat_id,
            self.uid,
            self._session_id,
            "new" if req.session_id is None else "resume",
            self._s.agy_model,
            time.monotonic() - began,
        )

    async def stop(self) -> None:
        conn, self._conn, self._session_id = self._conn, None, None
        if conn is not None:
            await conn.kill()
            await asyncio.to_thread(_kill_uid, self.uid)

    async def stop_if_idle(self, limit_s: float) -> None:
        async with self._process_lock:
            idle = time.monotonic() - self.last_used
            if self.running and not self.busy and idle > limit_s:
                await self.stop()
                logger.info("agent idle stop chat_id=%s idle=%.0fs", self.chat_id, idle)

    # ---- turns -----------------------------------------------------------

    async def _put_files(self, files: Sequence[str], rules: str | None = None) -> None:
        """Attachments (and, at the start of a turn, a clean workdir with its
        AGENTS.md: agy reads any AGENTS.md / GEMINI.md there as hard rules, so
        one left behind by an earlier turn must not survive)."""
        entries: list[tuple[str, Path | bytes]] = [(os.path.basename(f), Path(f)) for f in files]
        before = ":"
        if rules is not None:
            entries.append(("AGENTS.md", rules.encode()))
            before = f"mkdir -p '{self.workdir}'; find '{self.workdir}' -mindepth 1 -delete"
        if entries:
            await self._unpack(entries, into=self.workdir, before=before)

    def _prompt(self, text: str) -> None:
        assert self._conn is not None and self._turn is not None
        fut = self._conn.send(
            "session/prompt",
            {"sessionId": self._session_id, "prompt": [{"type": "text", "text": text}]},
        )
        # An error on a prompt that was steered away from is never awaited.
        fut.add_done_callback(lambda f: f.cancelled() or f.exception())
        self._turn.prompts.append(fut)

    async def run_turn(self, req: TurnRequest, rules: str) -> TurnResult:
        """``rules`` becomes AGENTS.md, which agy re-reads on every turn (and
        cuts at ~24,000 bytes)."""
        if self._turn is not None:
            return TurnResult(ok=False, error="busy")
        now = time.monotonic()
        # Starting agy is not on the clock; reset below once it is up.
        turn = _Turn(req.label, now + req.timeout_s, now + 2 * req.timeout_s, req.timeout_s)
        self._turn = turn
        self._ready.clear()
        try:
            try:
                same = self._session_id is not None and self._session_id == req.session_id
                async with self._process_lock:
                    if not (self.running and same and req.instructions is None):
                        await self._start(req)
                await self._put_files(req.files, rules)
                self._prompt(req.text)
            except Exception as exc:  # whatever it was, nothing was handed over
                return await self._start_failed(req, exc)
            now = time.monotonic()
            turn.deadline, turn.hard_deadline = now + req.timeout_s, now + 2 * req.timeout_s
            logger.info(
                "agent turn start %s limit=%ss chars=%s files=%s",
                req.label,
                req.timeout_s,
                len(req.text),
                len(req.files),
            )
            self._ready.set()
            error = await self._wait(turn)
            return self._finish(turn, error)
        finally:
            turn.closing = True
            self._turn = None
            self._ready.set()  # wakes a steer that arrived while starting
            self.last_used = time.monotonic()
            if self.running and self._context >= self._s.agy_compact_tokens:
                self._compaction = asyncio.create_task(self._compact())

    async def _compact(self) -> None:
        """Shrink the conversation between turns. Holds the process lock, so a
        turn that arrives meanwhile waits the few seconds this takes."""
        async with self._process_lock:
            conn = self._conn
            if conn is None or conn.closed or self.busy:
                return  # the next turn's end tries again
            began, before = time.monotonic(), self._context
            self._context, self._idle_text = 0, ""
            try:
                await conn.call(
                    "session/prompt",
                    {
                        "sessionId": self._session_id,
                        "prompt": [{"type": "text", "text": "/compact"}],
                    },
                    limit_s=120,
                )
            except (AcpError, AcpClosed, TimeoutError) as exc:
                logger.warning("agent compaction failed chat_id=%s err=%r", self.chat_id, exc)
                await self.stop()  # whatever state it is in, resume from disk
                return
            logger.info(
                "agent compacted chat_id=%s from=%s took=%.1fs text=%s",
                self.chat_id,
                before,
                time.monotonic() - began,
                _short(self._idle_text),
            )
            # What agy just reported is the size of the compaction itself; the next
            # turn brings the real one.
            self._context = 0

    async def _start_failed(self, req: TurnRequest, exc: Exception) -> TurnResult:
        text = f"{type(exc).__name__}: {exc}"
        if isinstance(exc, AcpError) and req.session_id and _LOST_RE.search(text):
            error = "session_lost"
        else:
            error = classify(text) if isinstance(exc, AcpError) else "start_failed"
        logger.error(
            "agent start failed %s error=%s detail=%s stderr=%s",
            req.label,
            error,
            text[:500],
            self._conn.stderr_tail if self._conn else "-",
        )
        await self.stop()
        return TurnResult(ok=False, error=error)

    async def _wait(self, turn: _Turn) -> str:
        """Until every prompt of the turn has returned. ``turn.closing`` is set
        with no ``await`` after the last check, so a steer either joins the turn
        or is refused; it can't fall in between."""
        while True:
            open_prompts = [p for p in turn.prompts if not p.done()]
            if not open_prompts:
                if self._remind(turn):
                    continue
                break
            left = turn.deadline - time.monotonic()
            if left <= 0:
                turn.closing = True
                return await self._cancel(open_prompts)
            # Short waits: a steer adds a prompt and moves the deadline.
            await asyncio.wait(open_prompts, timeout=min(left, 1.0))
        turn.closing = True
        last = turn.prompts[-1].exception()
        if last is None:
            _, found, detail = turn.said.rpartition(_ERROR_TEXT)
            if not found:
                return ""
            error = classify(detail)
            broken = error == "failed" and _BROKEN_RE.search(detail)
            return "session_lost" if broken else error
        if isinstance(last, AcpClosed):
            return "crash"
        logger.error("agent prompt failed %s detail=%s", turn.label, str(last)[:500])
        return classify(str(last))

    def _remind(self, turn: _Turn) -> bool:
        """Ask once for the answer when the turn ends without giving it. The model
        sometimes says "để em soi", looks things up, and then writes the result as
        plain text, which nobody sees (prod, 2026-12-31)."""
        if turn.reminded or not turn.unreported or _ERROR_TEXT in turn.said:
            return False
        if turn.prompts[-1].exception() is not None:
            return False
        turn.reminded = True
        try:
            self._prompt(_REPORT_PROMPT)
        except AcpClosed:
            return False
        now = time.monotonic()
        turn.deadline = min(max(turn.deadline, now + _REPORT_SECONDS), turn.hard_deadline)
        logger.warning("agent turn reminded to report %s text=%s", turn.label, _short(turn.said))
        return True

    async def _cancel(self, open_prompts: list[asyncio.Future[dict[str, Any]]]) -> str:
        """Stop the turn but keep the conversation. agy also stops the turn's
        background commands on a cancel."""
        with contextlib.suppress(AcpClosed):
            assert self._conn is not None
            self._conn.notify("session/cancel", {"sessionId": self._session_id})
            _, pending = await asyncio.wait(open_prompts, timeout=_CANCEL_GRACE_SECONDS)
            if pending:
                await self.stop()
        return "timeout"

    def _finish(self, turn: _Turn, error: str) -> TurnResult:
        elapsed = time.monotonic() - turn.started
        stuck = "; ".join(title for title, _ in turn.tools.values()) or "-"
        log = logger.error if error else logger.info
        log(
            "agent turn done %s outcome=%s elapsed=%.0fs limit=%ss steered=%s tools=[%s] "
            "context=%s session=%s%s%s",
            turn.label,
            error or "ok",
            elapsed,
            turn.limit_s,
            len(turn.prompts) - 1 - turn.reminded,
            ",".join(turn.used),
            self._context,
            self._session_id,
            # The only trace of why a turn did nothing (agy reports some errors
            # as plain text and ends the turn normally).
            f" text={_short(turn.said)}" if error or not turn.used else "",
            f" stuck={stuck} stderr={self._conn.stderr_tail if self._conn else '-'}"
            if error
            else "",
        )
        return TurnResult(
            ok=not error,
            error=error,
            session_id=self._session_id,
            steered_run_ids=tuple(turn.steered),
            elapsed_s=elapsed,
        )

    async def steer(self, text: str, files: Sequence[str], run_ids: Sequence[int]) -> bool:
        """Hand a new message to the turn that is running. ``False`` when there
        is none (any more): the caller starts a turn of its own."""
        turn = self._turn
        if turn is None:
            return False
        await self._ready.wait()  # agy may still be starting for this turn
        try:
            if files:
                await self._put_files(files)
            if turn.closing or self._turn is not turn:
                return False
            self._prompt(text)
        except (AcpClosed, OSError, RuntimeError) as exc:
            logger.warning("agent steer failed %s detail=%s", turn.label, exc)
            return False
        turn.steered += run_ids
        # The new message gets a full budget, within twice the turn's own.
        turn.deadline = min(time.monotonic() + turn.limit_s, turn.hard_deadline)
        logger.info(
            "agent turn steered %s at=+%.0fs chars=%s files=%s",
            turn.label,
            time.monotonic() - turn.started,
            len(text),
            len(files),
        )
        return True

    def _on_update(self, update: dict[str, Any]) -> None:
        turn = self._turn
        kind = update.get("sessionUpdate")
        if kind == "usage_update":
            self._context = int(update.get("used") or 0)
        elif kind == "agent_message_chunk":
            text = (update.get("content") or {}).get("text") or ""
            if turn is None:
                self._idle_text += text
            else:
                turn.said += text
        elif turn is not None and kind in ("tool_call", "tool_call_update"):
            call_id = str(update.get("toolCallId"))
            status = update.get("status")
            now = time.monotonic()
            own = _OWN_TOOL_RE.search(str(update.get("title") or ""))
            if call_id not in turn.tools and kind == "tool_call":
                title = f"{update.get('title') or 'tool'} {_short(update.get('rawInput'))}".strip()
                turn.tools[call_id] = (title, now)
                turn.used.append(str(update.get("title") or "tool")[:40])
                if own is None or own[1] not in _REPORTS | _NEUTRAL:
                    turn.unreported = turn.worked = True
            if status in ("completed", "failed") and call_id in turn.tools:
                title, began = turn.tools.pop(call_id)
                # agy may leave the title out of an update: go by the first one.
                name = own[1] if (own := _OWN_TOOL_RE.search(title)) else ""
                if name in _REPORTS or (name == "react_to_message" and not turn.worked):
                    # A reaction alone answers "cảm ơn nha", not a search.
                    turn.unreported = turn.unreported and status == "failed"
                elif name not in _NEUTRAL:
                    turn.unreported = True
                logger.info(
                    "agent step %s %s %s took=%.1fs at=+%.0fs",
                    turn.label,
                    status,
                    title,
                    now - began,
                    now - turn.started,
                )


class SessionPool:
    def __init__(self, settings: Settings) -> None:
        self._s = settings
        self._agents: dict[int, ChatAgent] = {}

    async def run_turn(self, req: TurnRequest, rules: str) -> TurnResult:
        agent = self._agents.get(req.chat_id)
        if agent is None:
            agent = self._agents[req.chat_id] = ChatAgent(self._s, req.chat_id, req.slot)
        return await agent.run_turn(req, rules)

    async def steer(
        self, chat_id: int, text: str, files: Sequence[str], run_ids: Sequence[int]
    ) -> bool:
        agent = self._agents.get(chat_id)
        return agent is not None and await agent.steer(text, files, run_ids)

    async def reap_forever(self) -> None:
        while True:
            await asyncio.sleep(_REAP_EVERY_SECONDS)
            for agent in list(self._agents.values()):
                try:
                    await agent.stop_if_idle(self._s.agy_idle_seconds)
                except Exception:
                    logger.exception("idle stop failed chat_id=%s", agent.chat_id)

    async def close(self) -> None:
        await asyncio.gather(*(a.stop() for a in self._agents.values()), return_exceptions=True)
