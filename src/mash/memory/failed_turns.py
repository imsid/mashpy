"""Unanswered turns: user messages whose request failed or was cancelled
before the agent replied.

A request the user started that fails saves a turn with the user's message,
no reply, and ``metadata["type"] == "failed_request"`` with the error; one the
user cancels saves the same with ``"cancelled_request"`` and no error. Replay
puts it in a ``<failed_request>`` or ``<cancelled_request>`` block at the top
of the next user message, so the agent knows what "try again" refers to.
Compaction reads the same block; Cortex leaves the turn out, since it holds no
answer.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

FAILED_REQUEST_TYPE = "failed_request"
CANCELLED_REQUEST_TYPE = "cancelled_request"
ERROR_CHARS = 300


def is_failed_turn(turn: Dict[str, Any]) -> bool:
    return (turn.get("metadata") or {}).get("type") == FAILED_REQUEST_TYPE


def is_cancelled_turn(turn: Dict[str, Any]) -> bool:
    return (turn.get("metadata") or {}).get("type") == CANCELLED_REQUEST_TYPE


def is_unanswered_turn(turn: Dict[str, Any]) -> bool:
    return is_failed_turn(turn) or is_cancelled_turn(turn)


def cancelled_turn_metadata() -> Dict[str, Any]:
    """The metadata key that marks a turn as cancelled."""
    return {"type": CANCELLED_REQUEST_TYPE}


def failed_turn_metadata(error_payload: Dict[str, Any]) -> Dict[str, Any]:
    """The metadata keys that mark a turn as failed, from ``classify_error``'s payload."""
    return {
        "type": FAILED_REQUEST_TYPE,
        "error": {
            "error_code": error_payload.get("error_code"),
            "error": str(error_payload.get("error") or ""),
        },
    }


def format_failed_request(user_message: str, metadata: Optional[Dict[str, Any]]) -> str:
    """The ``<failed_request>`` block replay puts before the next user message."""
    error = (metadata or {}).get("error") or {}
    detail = " ".join(str(error.get("error") or "").split())
    if len(detail) > ERROR_CHARS:
        detail = detail[: ERROR_CHARS - 1] + "…"
    code = error.get("error_code")
    reason = f"{code}: {detail}" if code and detail else str(code or detail or "unknown error")
    return (
        "<failed_request>\n"
        "This user message got no reply: the request failed, recorded by the system.\n"
        f"Error: {reason}\n"
        f"User message: {user_message}\n"
        "</failed_request>"
    )


def format_cancelled_request(user_message: str) -> str:
    """The ``<cancelled_request>`` block replay puts before the next user message."""
    return (
        "<cancelled_request>\n"
        "The user stopped this request before it got a reply, recorded by the system. "
        "Some of its work may already be done. Don't go on with it unless the user "
        "asks.\n"
        f"User message: {user_message}\n"
        "</cancelled_request>"
    )


def format_unanswered_request(turn: Dict[str, Any]) -> str:
    """The block of a failed or cancelled turn."""
    user_message = str(turn.get("user_message") or "")
    if is_cancelled_turn(turn):
        return format_cancelled_request(user_message)
    return format_failed_request(user_message, turn.get("metadata"))


__all__ = [
    "CANCELLED_REQUEST_TYPE",
    "FAILED_REQUEST_TYPE",
    "cancelled_turn_metadata",
    "failed_turn_metadata",
    "format_cancelled_request",
    "format_failed_request",
    "format_unanswered_request",
    "is_cancelled_turn",
    "is_failed_turn",
    "is_unanswered_turn",
]
