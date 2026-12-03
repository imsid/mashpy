"""A run's schedule: how often it ticks and when it expires.

A run with a schedule ticks every ``every`` seconds until its last step says
``done`` or ``expires_at`` passes. A run without one ticks once. Every
scheduled run is bounded: ``every`` is at least five minutes and
``expires_at`` at most 24 hours after the run starts.
"""

from __future__ import annotations

from typing import Any

MIN_EVERY_SECONDS = 5 * 60
MAX_LIFETIME_SECONDS = 24 * 60 * 60


class WorkflowScheduleError(ValueError):
    """A schedule outside the host's bounds, or malformed."""


def validate_schedule(schedule: dict[str, Any] | None, *, now: float) -> dict[str, Any] | None:
    """The normalized schedule ``{"every", "expires_at"}``, or None for one tick."""
    if schedule is None:
        return None
    if not isinstance(schedule, dict):
        raise WorkflowScheduleError("schedule must be an object with every and expires_at")
    unknown = set(schedule) - {"every", "expires_at"}
    if unknown:
        raise WorkflowScheduleError(f"schedule has unknown fields: {sorted(unknown)}")
    every = _number(schedule.get("every"), "every")
    expires_at = _number(schedule.get("expires_at"), "expires_at")
    if every < MIN_EVERY_SECONDS:
        raise WorkflowScheduleError(
            f"schedule.every must be at least {MIN_EVERY_SECONDS} seconds"
        )
    if expires_at <= now:
        raise WorkflowScheduleError("schedule.expires_at must be in the future")
    if expires_at > now + MAX_LIFETIME_SECONDS:
        raise WorkflowScheduleError(
            f"schedule.expires_at must be at most {MAX_LIFETIME_SECONDS} seconds from now"
        )
    return {"every": every, "expires_at": expires_at}


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise WorkflowScheduleError(f"schedule.{name} must be a number")
    return float(value)


__all__ = [
    "MAX_LIFETIME_SECONDS",
    "MIN_EVERY_SECONDS",
    "WorkflowScheduleError",
    "validate_schedule",
]
