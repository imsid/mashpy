"""Session reads over the memory store and runtime event log.

These read Postgres only, so the runtime and the host share them: the runtime
for its own agent, the host for any agent that uses the host's shared memory
store.
"""

from __future__ import annotations

from typing import Any, Sequence

from ..memory.board import board_stats, entry_author, entry_kind
from ..memory.store import MemoryStore
from .events import RuntimeStore
from .events.types import usage_totals


async def session_usage(
    runtime_store: RuntimeStore | None, session_id: str
) -> dict[str, Any]:
    """Tokens a session used, its routed requests included, by agent."""
    if runtime_store is None:
        return usage_totals([])
    return await runtime_store.session_usage(session_id)


def _is_companion(agent_id: str) -> bool:
    from mash.agents.companion import COMPANION_AGENT_ID

    return agent_id == COMPANION_AGENT_ID


async def context_tokens(store: MemoryStore, *, agent_id: str, session_id: str) -> int:
    """The latest turn's context size: its last model call's input, cached included, plus output.

    On the companion the session is a conversation, and its size is the board's.
    """
    if _is_companion(agent_id):
        last = await store.last_entry(session_id)
        return int((last or {}).get("board_tokens") or 0)
    turns = await store.get_turns(session_id=session_id, agent_id=agent_id, limit=1)
    if not turns:
        return 0
    value = turns[-1].get("context_tokens", 0)
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


async def session_info(
    store: MemoryStore,
    runtime_store: RuntimeStore | None,
    *,
    agent_id: str,
    session_id: str,
    model: Any,
    max_steps: Any,
) -> dict[str, Any]:
    # total_tokens is the true spend recorded in the event log: every agent's
    # requests in the session. context_tokens is the size of the latest
    # turn's context; on the companion, the board's size, which it compacts on.
    usage = await session_usage(runtime_store, session_id)
    return {
        "agent_id": agent_id,
        "session_id": session_id,
        "model": model,
        "max_steps": max_steps,
        "context_tokens": await context_tokens(
            store, agent_id=agent_id, session_id=session_id
        ),
        "total_tokens": usage["total_tokens"],
        "cache_read_tokens": usage["cache_read_tokens"],
        "cache_write_tokens": usage["cache_write_tokens"],
        "usage": usage,
    }


async def history_turns(
    store: MemoryStore, *, agent_id: str, session_id: str, limit: int | None = None
) -> list[dict[str, Any]]:
    """The agent's own turns in the session, oldest first: the last ``limit``
    when given. A conversation's entries, whichever agent wrote them, are
    ``board_entries``."""
    return await store.get_turns(session_id=session_id, agent_id=agent_id, limit=limit)


async def board(store: MemoryStore, *, session_id: str, threshold: int) -> dict[str, Any]:
    """A conversation's board in numbers: size against the companion's
    ``threshold``, the last summary and the share each author filled."""
    entries = await store.read_board(session_id)
    return {"session_id": session_id, **board_stats(entries, threshold=threshold)}


def _board_entry(entry: dict[str, Any]) -> dict[str, Any]:
    meta = entry.get("metadata") or {}
    kind = entry_kind(entry)
    row: dict[str, Any] = {
        "seq": entry["seq"],
        "trace_id": entry["trace_id"],
        "agent_id": entry["agent_id"],
        "author": entry_author(entry),
        "kind": kind,
        "created_at": entry["created_at"],
        "tokens": entry["tokens"],
        "board_tokens": entry["board_tokens"],
        "user_message": entry["user_message"],
        "agent_response": entry["agent_response"],
    }
    if kind == "summary":
        row["covers"] = meta.get("covers")
        row["reason"] = meta.get("reason")
    if kind == "failed":
        row["error"] = meta.get("error")
    return row


async def board_entries(
    store: MemoryStore,
    *,
    session_id: str,
    after: int | None = None,
    before: int | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """A conversation's entries with ``after < seq < before``, in ``seq``
    order: each with its kind, author, size and running board size, in full.
    With only ``before``, the last ``limit`` before it."""
    entries = await store.read_entries(session_id, after=after, before=before, limit=limit)
    return [_board_entry(entry) for entry in entries]


async def list_sessions(
    store: MemoryStore,
    *,
    agent_id: str,
    limit: int,
    app_id: str | None = None,
    session_ids: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """The agent's most recently active sessions; on the companion, its
    conversations. ``session_ids`` keeps only those sessions."""
    if _is_companion(agent_id):
        return await store.list_board_sessions(
            limit=limit, app_id=app_id, session_ids=session_ids
        )
    return await store.list_sessions(
        agent_id=agent_id, limit=limit, app_id=app_id, session_ids=session_ids
    )


async def session_signals(
    store: MemoryStore, *, agent_id: str, session_id: str, limit: int | None = None
) -> list[dict[str, Any]]:
    return await store.get_session_signals(
        session_id=session_id, agent_id=agent_id, limit=limit
    )
