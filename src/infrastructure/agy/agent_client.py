"""The worker's side of the ``agent`` service. Never raises: a service that is
down or restarting is just another failed turn."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict
from typing import Any

import httpx

from src.infrastructure.agy.turn import TurnRequest, TurnResult
from src.infrastructure.config import Settings
from src.shared.logger import get_logger

logger = get_logger(__name__)

# A steer can wait for agy to finish starting for the turn it joins.
_STEER_TIMEOUT_SECONDS = 120


class AgentClient:
    def __init__(self, settings: Settings) -> None:
        self._base = settings.agent_url
        self._headers = {"Authorization": f"Bearer {settings.agent_token}"}
        self._turn_timeout = settings.reply_timeout_max

    async def _post(self, path: str, body: dict[str, Any], limit_s: float) -> dict[str, Any]:
        async with httpx.AsyncClient(
            headers=self._headers, timeout=httpx.Timeout(limit_s, connect=10)
        ) as http:
            response = await http.post(f"{self._base}{path}", json=body)
            response.raise_for_status()
            return response.json()

    async def run_turn(self, req: TurnRequest) -> TurnResult:
        try:
            raw = await self._post("/turn", asdict(req), self._turn_timeout)
            raw["steered_run_ids"] = tuple(raw["steered_run_ids"])
            return TurnResult(**raw)
        except httpx.ConnectError as exc:
            logger.error("agent unreachable %s err=%s", req.label, exc)
            return TurnResult(ok=False, error="agent_down")
        except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
            logger.error("agent call failed %s err=%s: %s", req.label, type(exc).__name__, exc)
            return TurnResult(ok=False, error="agent_lost")

    async def steer(
        self, chat_id: int, text: str, files: Sequence[str], run_ids: Sequence[int]
    ) -> bool:
        body = {
            "chat_id": chat_id,
            "text": text,
            "files": list(files),
            "run_ids": list(run_ids),
        }
        try:
            return bool((await self._post("/steer", body, _STEER_TIMEOUT_SECONDS))["accepted"])
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            logger.warning("steer call failed chat_id=%s err=%s", chat_id, exc)
            return False
