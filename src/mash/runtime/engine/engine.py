"""The request engine: runs an agent's requests in its process.

Each request runs as an asyncio task over a ``RequestRun``. Its durable state
is the request's row in ``runtime_request`` (its status) and its events, so
the engine holds nothing that a restart would lose:

- ``open`` continues every request of the agent whose status is ``running``.
  That one query is all recovery costs; an idle engine makes no others.
- At most ``MASH_AGENT_MAX_RUNNING`` requests (default 32) work at once; the
  others wait for a slot, recovered requests included. A request gives its
  slot back while it waits on the user.
- ``cancel_request`` stops the request's loop at the next step boundary, saves
  its message as a cancelled turn and records it cancelled. A companion
  request that has handed its message off is left to end; the cancel is for
  the request it started.
- ``continue_request`` runs a request on from its events; recovery
  calls it for each running request when the engine opens.
- ``answer_interaction`` checks the answer against the interaction's schema,
  stores it and wakes the loop waiting on it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from typing import TYPE_CHECKING, Any

from ..events import RequestStatus, RuntimeEventType
from ..factory import is_companion
from ..requests import pending_interactions, saves_unanswered_turn
from .loop import RequestRun
from .route import routed_request_id
from .steps import (
    emit_interaction_ack,
    emit_request_cancelled,
    fail_request,
    interaction_response_error,
    persist_cancelled_turn,
)

if TYPE_CHECKING:
    from ..service import AgentRuntime

logger = logging.getLogger(__name__)

# A request continued this many times after a crash without finishing fails,
# so a request that crashes its process every time cannot loop forever.
MAX_RECOVERIES = 10

MASH_AGENT_MAX_RUNNING_ENV = "MASH_AGENT_MAX_RUNNING"
DEFAULT_AGENT_MAX_RUNNING = 32


def agent_max_running() -> int:
    """Requests one agent process works on at once, from ``MASH_AGENT_MAX_RUNNING``."""
    raw = (os.environ.get(MASH_AGENT_MAX_RUNNING_ENV) or "").strip()
    if not raw:
        return DEFAULT_AGENT_MAX_RUNNING
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        raise ValueError(
            f"{MASH_AGENT_MAX_RUNNING_ENV} must be a positive integer, got {raw!r}"
        )
    return value


class InteractionClosedError(RuntimeError):
    """Raised when an answer names an interaction that is not open."""


class InvalidInteractionResponseError(ValueError):
    """Raised when an answer is not one its interaction's schema allows."""


class RequestEngine:
    def __init__(self, runtime: "AgentRuntime") -> None:
        self._runtime = runtime
        self._runs: dict[str, RequestRun] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        # At most this many requests work at once; the rest stay running in
        # storage and wait for a slot, recovered requests included. A request
        # waiting on the user or on its children holds no slot.
        self.max_running = agent_max_running()
        self._slots = asyncio.Semaphore(self.max_running)

    @property
    def _store(self) -> Any:
        return self._runtime.runtime_store

    async def open(self) -> None:
        for request_id in await self._store.list_running_requests(self._runtime.agent_id):
            if request_id in self._tasks:
                continue
            try:
                await self._recover(request_id)
            except Exception:
                logger.exception("could not recover request %s", request_id)

    async def close(self) -> None:
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        # A cancelled task leaves its request running, so the next open
        # continues it.
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._runs.clear()

    async def start_request(
        self,
        *,
        request_id: str,
        message: str,
        session_id: str,
        request_metadata: dict[str, Any],
    ) -> None:
        run = RequestRun(
            self._runtime,
            request_id=request_id,
            message=message,
            session_id=session_id,
            request_metadata=request_metadata,
            slots=self._slots,
        )
        # A cancelled run in the session still finishes the step it was on
        # (a tool call, a model call); the new request starts after it, so
        # the two never run in one session at once. Cancel reports the
        # request cancelled at once, so a caller may resubmit to the session
        # before that step ends.
        finishing = [
            task
            for other_id, other in self._runs.items()
            if other.session_id == session_id
            and other.cancelled.is_set()
            and (task := self._tasks.get(other_id)) is not None
            and not task.done()
        ]
        self._runs[request_id] = run
        self._spawn(request_id, self._run_after(finishing, run))

    @staticmethod
    async def _run_after(finishing: list[asyncio.Task[None]], run: RequestRun) -> None:
        if finishing:
            # wait() leaves the tasks running if this one is cancelled.
            await asyncio.wait(finishing)
        await run.run()

    async def continue_request(self, request_id: str) -> None:
        """Run the request again from its events, once it is recorded running.

        A cancelled loop may still be finishing its last step; the new loop
        starts after it, from the events that step leaves.
        """
        previous = self._tasks.get(request_id)
        run = self._runs.get(request_id)
        if previous is not None and run is not None and not run.cancelled.is_set():
            return
        self._spawn(request_id, self._continue(request_id, previous))

    async def get_request_status(self, *, request_id: str) -> dict[str, Any]:
        status = await self._store.get_request_lifecycle(request_id)
        if status is None:
            raise KeyError(f"request '{request_id}' not found")
        return {"request_id": request_id, "status": status.value}

    async def cancel_request(self, *, request_id: str) -> dict[str, Any]:
        status = await self._store.get_request_lifecycle(request_id)
        if status is None:
            raise KeyError(f"request '{request_id}' not found")
        if status.terminal:
            return {
                "request_id": request_id,
                "status": status.value,
                "message": "request is already in a terminal state",
            }
        run = self._runs.get(request_id)
        if is_companion(self._runtime):
            # A handoff being posted finishes first; none starts after this.
            async with run.handoff if run is not None else contextlib.nullcontext():
                if await self._store.has_request(routed_request_id(request_id)):
                    # The routed request answers the message now, and writes its
                    # one board entry. The companion's request only has to end
                    # with ``routed``, which is how the event finds that request.
                    return {
                        "request_id": request_id,
                        "status": status.value,
                        "message": "request has handed its message off",
                    }
                if run is not None:
                    run.cancel()
        events = await self._store.list_request_events(request_id)
        trace_id = next((e.trace_id for e in events if e.trace_id), None)
        session_id = next((e.session_id for e in events if e.session_id), None)
        # Clears the request's open prompts. A later resume opens new ones.
        for interaction_id in pending_interactions(events):
            await emit_interaction_ack(
                self._runtime,
                request_id,
                session_id,
                trace_id,
                interaction_id=interaction_id,
                response=None,
                cancelled=True,
            )
        if run is not None:
            # The step running now finishes; the loop stops before the next. It
            # stops before the turn is saved, so it can't complete the request
            # with a reply the board doesn't have.
            run.cancel()
        await self._save_cancelled_turn(request_id, session_id, trace_id)
        await emit_request_cancelled(self._runtime, request_id, session_id, trace_id)
        return {
            "request_id": request_id,
            "status": RequestStatus.CANCELLED.value,
            "message": "request has been cancelled",
        }

    async def answer_interaction(
        self, *, request_id: str, interaction_id: str, response: Any
    ) -> None:
        """Store the answer to an open interaction and wake the request.

        Raises ``KeyError`` for an unknown interaction,
        ``InvalidInteractionResponseError`` for an answer its schema does not
        allow, and ``InteractionClosedError`` once it has an answer, a timeout
        or a cancel.
        """
        events = await self._store.list_request_events(request_id)
        opened = next(
            (
                event
                for event in events
                if event.event_type == RuntimeEventType.INTERACTION_START.value
                and (event.payload or {}).get("interaction_id") == interaction_id
            ),
            None,
        )
        if opened is None:
            raise KeyError(f"interaction '{interaction_id}' not found")
        invalid = interaction_response_error((opened.payload or {}).get("schema"), response)
        if invalid is not None:
            raise InvalidInteractionResponseError(invalid)
        stored = await emit_interaction_ack(
            self._runtime,
            request_id,
            opened.session_id,
            opened.trace_id,
            interaction_id=interaction_id,
            response=response,
        )
        payload = stored.payload or {}
        if (
            payload.get("cancelled")
            or payload.get("timed_out")
            or payload.get("response") != response
        ):
            raise InteractionClosedError(
                f"interaction '{interaction_id}' is no longer open"
            )
        run = self._runs.get(request_id)
        if run is not None:
            run.wake_interaction(interaction_id)

    # --- internals -----------------------------------------------------------

    async def _save_cancelled_turn(
        self, request_id: str, session_id: str | None, trace_id: str | None
    ) -> None:
        """Save the request's message as a cancelled turn, before the cancel is
        announced: the user may post the session's next message at once."""
        try:
            accepted = await self._accepted(request_id)
            if not session_id or not saves_unanswered_turn(accepted["request_metadata"]):
                return
            await persist_cancelled_turn(
                self._runtime,
                session_id,
                trace_id,
                accepted["message"],
                accepted["request_metadata"],
            )
        except Exception:
            # The cancel still happens; only the replayed turn is lost.
            logger.exception("could not save the cancelled turn of request %s", request_id)

    async def _accepted(self, request_id: str) -> dict[str, Any]:
        events = await self._store.list_request_events(request_id)
        accepted = next(
            (e for e in events if e.event_type == RuntimeEventType.INVOKE_AGENT_START.value),
            None,
        )
        if accepted is None:
            raise KeyError(f"request '{request_id}' not found")
        payload = accepted.payload or {}
        return {
            "message": str(payload.get("message") or ""),
            "session_id": str(payload.get("initial_session_id") or accepted.session_id or ""),
            "request_metadata": dict(payload.get("request_metadata") or {}),
            "trace_id": accepted.trace_id,
        }

    async def _recover(self, request_id: str) -> None:
        recoveries = await self._store.count_recovery(request_id)
        if recoveries > MAX_RECOVERIES:
            accepted = await self._accepted(request_id)
            await fail_request(
                self._runtime,
                request_id,
                accepted["session_id"],
                accepted["trace_id"],
                {
                    "error": (
                        f"the request did not finish after {MAX_RECOVERIES} "
                        "recoveries; rerun it to start over"
                    ),
                    "error_type": "recovery_limit",
                    "retryable": False,
                },
            )
            return
        await self.continue_request(request_id)

    async def _continue(
        self, request_id: str, previous: "asyncio.Task[None] | None"
    ) -> None:
        if previous is not None:
            await asyncio.gather(previous, return_exceptions=True)
        if await self._store.get_request_lifecycle(request_id) is not RequestStatus.RUNNING:
            return
        accepted = await self._accepted(request_id)
        run = RequestRun(
            self._runtime,
            request_id=request_id,
            message=accepted["message"],
            session_id=accepted["session_id"],
            request_metadata=accepted["request_metadata"],
            slots=self._slots,
        )
        self._runs[request_id] = run
        await run.run()

    def _spawn(self, request_id: str, coro: Any) -> None:
        task = asyncio.create_task(
            coro, name=f"mash-request-{self._runtime.agent_id}-{request_id}"
        )
        self._tasks[request_id] = task

        def _done(_: asyncio.Task[None]) -> None:
            if self._tasks.get(request_id) is task:
                self._tasks.pop(request_id, None)
                self._runs.pop(request_id, None)

        task.add_done_callback(_done)


__all__ = [
    "DEFAULT_AGENT_MAX_RUNNING",
    "MASH_AGENT_MAX_RUNNING_ENV",
    "InteractionClosedError",
    "InvalidInteractionResponseError",
    "MAX_RECOVERIES",
    "RequestEngine",
    "agent_max_running",
]
