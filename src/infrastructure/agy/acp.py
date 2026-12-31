"""Minimal Agent Client Protocol client: JSON-RPC over the stdio of ``agy acp``.

Verified on agy 1.6.6:

- ``session/resume`` restores a conversation without replaying it, but not its
  model: ``session/set_model`` has to follow every new/resume.
- An unknown session id fails with ``-32603 Failed to read session …``.
- A second ``session/prompt`` while a turn runs **steers** it: agy reads the new
  text after its current step (a running shell command moves to the background,
  so within seconds). The first call then returns ``end_turn`` at once and the
  last one returns when all the work is done.
- A turn stays open while a background command it started is still running.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from src.shared.logger import get_logger

logger = get_logger(__name__)

# One line can carry a whole tool output (a file read, a web page).
_LINE_LIMIT = 32 * 1024 * 1024
_STDERR_TAIL = 2000


class AcpError(Exception):
    """agy answered a request with an error."""


class AcpClosed(Exception):
    """The ``agy acp`` process is gone."""


class AcpConnection:
    def __init__(self, on_update: Callable[[dict[str, Any]], None]) -> None:
        self._on_update = on_update
        self._proc: asyncio.subprocess.Process | None = None
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next_id = 0
        self._tasks: list[asyncio.Task[None]] = []
        self._stderr = b""
        self.closed = False

    async def start(self, cmd: Sequence[str], *, cwd: str, env: Mapping[str, str]) -> None:
        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=cwd,
            env=dict(env),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=_LINE_LIMIT,
            start_new_session=True,
            umask=0o077,  # what it drops in /tmp is not for the other chats
        )
        self._tasks = [
            asyncio.create_task(self._read_stdout()),
            asyncio.create_task(self._read_stderr()),
        ]
        await self.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}}, limit_s=60)

    @property
    def stderr_tail(self) -> str:
        return self._stderr.decode(errors="replace").strip().replace("\n", " | ") or "-"

    async def _read_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        while chunk := await self._proc.stderr.read(4096):
            self._stderr = (self._stderr + chunk)[-_STDERR_TAIL:]

    async def _read_stdout(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            while True:
                try:
                    line = await self._proc.stdout.readline()
                except ValueError:  # a single line over _LINE_LIMIT
                    logger.warning("acp line over limit, skipped")
                    continue
                if not line:
                    return
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if isinstance(msg, dict):
                    self._dispatch(msg)
        finally:
            self.closed = True
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(AcpClosed("agy acp exited"))
            self._pending.clear()

    def _dispatch(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        if method == "session/update":
            update = (msg.get("params") or {}).get("update")
            if isinstance(update, dict):
                try:
                    self._on_update(update)
                except Exception:
                    logger.exception("acp update handler failed")
        elif method and "id" in msg:
            self._answer_request(msg)
        elif (fut := self._pending.pop(msg.get("id", -1), None)) is not None and not fut.done():
            if "error" in msg:
                error = msg["error"] if isinstance(msg["error"], dict) else {}
                detail = error.get("data")
                text = str(error.get("message") or msg["error"])
                fut.set_exception(AcpError(f"{text} {detail}" if detail else text))
            else:
                fut.set_result(msg.get("result") or {})

    def _answer_request(self, msg: dict[str, Any]) -> None:
        """agy asking us something. Nobody is there to ask, and it runs with
        every permission already granted, so allow what still gets here."""
        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": msg["id"]}
        if msg["method"] == "session/request_permission":
            options = (msg.get("params") or {}).get("options") or []
            pick = next((o for o in options if str(o.get("kind", "")).startswith("allow")), None)
            outcome = (
                {"outcome": "selected", "optionId": pick["optionId"]}
                if pick
                else {"outcome": "cancelled"}
            )
            reply["result"] = {"outcome": outcome}
        else:
            reply["error"] = {"code": -32601, "message": "unsupported"}
        self._write(reply)

    def _write(self, msg: dict[str, Any]) -> None:
        if self.closed or self._proc is None or self._proc.stdin is None:
            raise AcpClosed("agy acp exited")
        self._proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode())

    def send(self, method: str, params: dict[str, Any]) -> asyncio.Future[dict[str, Any]]:
        """Write a request now; the returned future is its answer."""
        self._next_id += 1
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._write({"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params})
        self._pending[self._next_id] = fut
        return fut

    async def call(self, method: str, params: dict[str, Any], *, limit_s: float) -> dict[str, Any]:
        return await asyncio.wait_for(self.send(method, params), limit_s)

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    async def kill(self) -> None:
        self.closed = True
        proc = self._proc
        if proc is not None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), 5)
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
