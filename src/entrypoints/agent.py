"""The ``agent`` service: the only place ``agy`` runs.

Exactly one replica — a chat's conversation has one process writing it, and this
one holds them all (``infrastructure/agy/session_pool.py``).

``POST /turn`` runs a turn and answers when it is over. ``POST /steer`` adds a
message to the turn that is running.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
from collections.abc import AsyncIterator
from dataclasses import asdict

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from src.infrastructure.agy.mcp_servers import read_prompts
from src.infrastructure.agy.prompt_builder import build_rules
from src.infrastructure.agy.session_pool import SessionPool
from src.infrastructure.agy.turn import TurnRequest
from src.infrastructure.config import get_settings
from src.shared.logger import get_logger

logger = get_logger(__name__)


def build_app() -> Starlette:
    settings = get_settings()
    pool = SessionPool(settings)
    # Which external servers passed the startup check is only known here.
    rules = build_rules(read_prompts())
    expected = f"Bearer {settings.agent_token}"

    def allowed(request: Request) -> bool:
        return hmac.compare_digest(request.headers.get("authorization", ""), expected)

    async def turn(request: Request) -> JSONResponse:
        if not allowed(request):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        body = await request.json()
        for key in ("files", "run_ids"):
            body[key] = tuple(body[key])
        result = await pool.run_turn(TurnRequest(**body), rules)
        return JSONResponse(asdict(result))

    async def steer(request: Request) -> JSONResponse:
        if not allowed(request):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        body = await request.json()
        accepted = await pool.steer(body["chat_id"], body["text"], body["files"], body["run_ids"])
        return JSONResponse({"accepted": accepted})

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        reaper = asyncio.create_task(pool.reap_forever())
        yield
        reaper.cancel()
        await pool.close()

    return Starlette(
        routes=[
            Route("/turn", turn, methods=["POST"]),
            Route("/steer", steer, methods=["POST"]),
            Route("/health", health),
        ],
        lifespan=lifespan,
    )


def main() -> None:
    settings = get_settings()
    uvicorn.run(
        build_app(),
        host="0.0.0.0",
        port=settings.agent_port,
        log_level=settings.log_level.lower(),
        access_log=False,
        # uvloop's subprocesses take no `umask`, which acp.py relies on.
        loop="asyncio",
        # A turn can last minutes; `docker stop` waits 10s before SIGKILL.
        timeout_graceful_shutdown=3,
    )


if __name__ == "__main__":
    main()
