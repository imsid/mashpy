"""A schedule's cron expression: when it fires and how long it may last.

A schedule fires at the times of a 5-field cron expression, read in UTC. Mash
does no time zone conversion: an application that wants a local time sends
the UTC cron for it.

Every schedule is bounded. Its cron times are at least ``MIN_GAP_SECONDS``
apart. A schedule whose cron times are less than ``WATCH_GAP_SECONDS`` apart
is a watch and needs an ``until`` at most ``MAX_WATCH_SECONDS`` away; a
schedule that fires hourly or less often may run until it is cancelled.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from croniter import croniter

MIN_GAP_SECONDS = 5 * 60
WATCH_GAP_SECONDS = 60 * 60
MAX_WATCH_SECONDS = 24 * 60 * 60
# How far ahead the shortest gap is looked for: enough cron times to see a
# yearly pattern, capped for expressions that fire often.
_GAP_SCAN_TIMES = 1000
_GAP_SCAN_SECONDS = 366 * 24 * 60 * 60


class WorkflowScheduleError(ValueError):
    """A schedule outside the host's bounds, or malformed."""


def next_fire_at(cron: str, after: float) -> float:
    """The first cron time strictly after ``after`` (epoch seconds, UTC)."""
    start = datetime.fromtimestamp(after, tz=timezone.utc)
    return float(croniter(cron, start).get_next(float))


def shortest_gap(cron: str, *, now: float) -> float:
    """The shortest gap between consecutive cron times, looking ahead from now."""
    it = croniter(cron, datetime.fromtimestamp(now, tz=timezone.utc))
    previous = float(it.get_next(float))
    shortest = float("inf")
    for _ in range(_GAP_SCAN_TIMES):
        current = float(it.get_next(float))
        shortest = min(shortest, current - previous)
        if shortest < MIN_GAP_SECONDS or current - now > _GAP_SCAN_SECONDS:
            break
        previous = current
    return shortest


def validate_schedule(
    cron: Any, until: Any = None, *, now: float
) -> dict[str, Any]:
    """The normalized ``{"cron", "until"}``, or :class:`WorkflowScheduleError`."""
    if not isinstance(cron, str) or len(cron.split()) != 5:
        raise WorkflowScheduleError(
            "cron must be a 5-field cron expression (minute hour day month weekday), in UTC"
        )
    expression = " ".join(cron.split())
    if not croniter.is_valid(expression):
        raise WorkflowScheduleError(f"cron '{expression}' is not a valid cron expression")
    if until is not None:
        if isinstance(until, bool) or not isinstance(until, (int, float)):
            raise WorkflowScheduleError("until must be epoch seconds")
        until = float(until)
        if until <= now:
            raise WorkflowScheduleError("until must be in the future")
    try:
        gap = shortest_gap(expression, now=now)
    except (ValueError, KeyError) as exc:
        raise WorkflowScheduleError(f"cron '{expression}' never fires: {exc}") from exc
    if gap < MIN_GAP_SECONDS:
        raise WorkflowScheduleError(
            f"cron '{expression}' fires less than {MIN_GAP_SECONDS // 60} minutes apart"
        )
    if gap < WATCH_GAP_SECONDS and (until is None or until > now + MAX_WATCH_SECONDS):
        raise WorkflowScheduleError(
            f"cron '{expression}' fires more than once an hour, so it needs an "
            f"until at most {MAX_WATCH_SECONDS // 3600} hours away"
        )
    return {"cron": expression, "until": until}


__all__ = [
    "MAX_WATCH_SECONDS",
    "MIN_GAP_SECONDS",
    "WATCH_GAP_SECONDS",
    "WorkflowScheduleError",
    "next_fire_at",
    "shortest_gap",
    "validate_schedule",
]
