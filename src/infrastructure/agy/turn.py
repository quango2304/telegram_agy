"""What the worker and the ``agent`` service say to each other."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class TurnRequest:
    """One turn, as the worker sends it."""

    chat_id: int
    slot: int  # chat_sessions.id; decides the uid
    session_id: str | None  # None starts a new conversation
    mcp_key: str
    # Standing instructions, only when the conversation doesn't carry this
    # version yet: agy appends them, it never replaces.
    instructions: str | None
    text: str
    files: tuple[str, ...]
    run_ids: tuple[int, ...]
    timeout_s: int
    label: str


@dataclass(frozen=True)
class TurnResult:
    ok: bool
    # "" when ok, else: busy (a turn is already running), session_lost (gone or
    # unusable: start a new conversation), start_failed, crash (the process died), timeout, quota,
    # transient (upstream 5xx/429), unknown_model, auth, failed. The client adds
    # agent_down (nothing was handed over) and agent_lost (cut off mid-turn).
    error: str = ""
    session_id: str | None = None
    # Runs that joined this turn through ``steer``.
    steered_run_ids: tuple[int, ...] = ()
    elapsed_s: float = 0.0
