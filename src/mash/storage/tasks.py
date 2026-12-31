"""Stopping tasks that query the database."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from typing import Any

# How long a cancelled task gets before it is cancelled again.
RECANCEL_SECONDS = 2.0


async def cancel_and_wait(tasks: Iterable[asyncio.Task[Any]]) -> None:
    """Cancel ``tasks`` and wait until each has ended, whatever it raised.

    One cancel is not enough: psycopg sometimes drops one that lands in the
    middle of a query, and the task then goes on as if nothing happened. So a
    task still running after ``RECANCEL_SECONDS`` is cancelled again.
    """
    pending = {task for task in tasks if not task.done()}
    while pending:
        for task in pending:
            task.cancel()
        done, pending = await asyncio.wait(pending, timeout=RECANCEL_SECONDS)
        for task in done:
            # Read, so asyncio doesn't log it as never retrieved.
            if not task.cancelled():
                task.exception()


__all__ = ["RECANCEL_SECONDS", "cancel_and_wait"]
