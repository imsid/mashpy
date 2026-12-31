"""EventService: the session queues, run by the host.

An event is inserted ``queued``. Dequeue starts a session's oldest queued
event when the session has none started, and submits
it to the host's companion as a request whose id is derived from the session
and event ids. The companion answers the message itself, or starts one agent's
request in the session and ends with ``routed`` naming it. When that agent's
result goes back to the companion, the watcher starts the companion's next
decision, and so on until a request ends with the reply (``loop.py``). A
watcher per started event follows this chain to its end, has the companion
summarize the board when the turn filled it, copies the outcome onto the row,
and dequeues the next event; the session's other events wait for the whole
loop. Every step is idempotent, so the host can restart at any point: on
start it watches every started event again and dequeues every session with
queued events.

The event's stream, answers and handoffs reach the running request directly,
through the host, with no model call. Each request's frames follow the ones
before it, numbered on, so a reader resumes with one ``after``. An agent's end
in the middle of the loop is sent as ``agent.completed`` or ``agent.error``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, AsyncIterator, Optional

from mash.runtime.client import (
    AgentClientError,
    AgentRequestRefusedError,
    AgentUnavailableError,
)
from mash.runtime.events import RuntimeEventType
from mash.runtime.requests import pending_interactions
from mash.storage.tasks import cancel_and_wait

from .models import (
    CANCELLED,
    CLOSED,
    COMPLETED,
    FAILED,
    QUEUED,
    RUNNING,
    STARTED,
    WAITING,
    EventRecord,
    EventNotFoundError,
    EventTerminalError,
    SessionRecord,
    event_request_id,
)
from .loop import LoopRequest, read_loop, start_decision
from .store import EventStore

if TYPE_CHECKING:
    from mash.runtime.host.host import Host

logger = logging.getLogger(__name__)

END_FRAMES = {
    "request.completed": COMPLETED,
    "request.error": FAILED,
    "request.cancelled": CANCELLED,
}
# An agent's end when its result goes back to the companion.
STEP_FRAMES = {"request.completed": "agent.completed", "request.error": "agent.error"}
_FRAME_FOR_STATUS = {status: frame for frame, status in END_FRAMES.items()}
# A watcher retries a stream or a submit that failed this long after it,
# doubling up to the cap.
_RETRY_BASE_SECONDS = 0.5
_RETRY_MAX_SECONDS = 30.0
KEEPALIVE_SECONDS = 15.0


class _CancelledBetweenRequests(Exception):
    """The event was cancelled after one request of its loop ended and before
    the next started, so no request is there to cancel."""


@dataclass(frozen=True)
class NewEvent:
    """A new event's body, checked by the route."""

    event_id: str
    app_id: str
    policy_id: str
    message: str
    context: Optional[str] = None
    metadata: Optional[dict[str, Any]] = None
    structured_output: Optional[dict[str, Any]] = None
    # The poster's W3C trace headers, so the request joins the caller's trace.
    traceparent: Optional[str] = None
    tracestate: Optional[str] = None
    # Who posted it: "user" through the API, "workflow" for a run's exit event.
    source: str = "user"
    # The member agent the poster names: the companion routes the message to
    # it without classifying it.
    agent_id: Optional[str] = None

    def body(self) -> dict[str, Any]:
        stored: dict[str, Any] = {
            "app_id": self.app_id,
            "message": self.message,
            "source": self.source,
        }
        for key in (
            "context", "metadata", "structured_output", "traceparent", "tracestate", "agent_id"
        ):
            value = getattr(self, key)
            if value is not None:
                stored[key] = value
        return stored


def _companion_id() -> str:
    from mash.agents.companion import COMPANION_AGENT_ID

    return COMPANION_AGENT_ID


class EventService:
    def __init__(self, host: "Host", store: EventStore) -> None:
        self._host = host
        self._store = store
        self._watchers: dict[tuple[str, str], asyncio.Task[None]] = {}
        # Each session's change signal, set and replaced when one of its
        # events changes status, so every stream waiting on it wakes.
        self._changes: dict[str, asyncio.Event] = {}
        # Set and replaced when any session gets a new event.
        self._new_event = asyncio.Event()
        # Events cancelled while they run. The watcher reads it where no request
        # is there to cancel: before the first one, and between two of a loop.
        self._cancelling: set[tuple[str, str]] = set()
        self._dequeue_locks: dict[str, asyncio.Lock] = {}
        self._started = False

    @property
    def store(self) -> EventStore:
        return self._store

    # --- lifecycle -----------------------------------------------------------

    async def start(self) -> None:
        """Watch every started event and dequeue every session with queued ones."""
        self._started = True
        after = 0
        while True:
            page = await self._store.list_events(statuses=[STARTED], after_seq=after, limit=500)
            for record in page:
                self._watch(record)
            if len(page) < 500:
                break
            after = page[-1].seq
        for session_id in await self._store.sessions_with_queued():
            await self.dequeue(session_id)

    async def close(self) -> None:
        self._started = False
        # Again if one started the next event's before it stopped.
        while self._watchers:
            watchers, self._watchers = self._watchers, {}
            await cancel_and_wait(watchers.values())

    # --- events --------------------------------------------------------------

    async def post_event(self, session_id: str, new: NewEvent) -> tuple[EventRecord, bool]:
        """Insert a new event, or return the row of a seen one; ``(record, created)``.

        A seen ``(session_id, event_id)`` returns its row whatever the body.
        A new session records this host's id. Raises ``PolicyNotFoundError``
        and ``SessionMismatchError``.
        """
        existing = await self._store.get_event(session_id, new.event_id)
        if existing is not None:
            return existing, False
        record, created = await self._store.insert_event(
            session_id,
            new.event_id,
            host_id=self._host.host_id,
            policy_id=new.policy_id,
            body=new.body(),
        )
        if created:
            self._changed(session_id)
            self._new_event.set()
            self._new_event = asyncio.Event()
            await self.dequeue(session_id)
            record = await self._store.get_event(session_id, new.event_id) or record
        return record, created

    async def dequeue(self, session_id: str) -> None:
        """Start the session's next event, if it may start, and watch it."""
        lock = self._dequeue_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            claimed = await self._store.claim_next(session_id)
            if claimed is None:
                return
            record, session, policy = claimed
            self._changed(session_id)
            self._watch(record, session=session, policy=policy)

    async def cancel(self, session_id: str, event_id: str) -> EventRecord:
        """Cancel a queued event, or the request of a started one and its children.

        Raises ``EventNotFoundError`` and ``EventTerminalError``.
        """
        record = await self._require(session_id, event_id)
        if record.status == QUEUED:
            cancelled = await self._store.cancel_queued(session_id, event_id)
            if cancelled is not None:
                self._changed(session_id)
                return cancelled
            record = await self._require(session_id, event_id)
        if record.status != STARTED:
            raise EventTerminalError(f"event '{event_id}' is {record.status}")
        request_id = str(record.request_id)
        runtime_store = self._host.get_runtime_store()
        # Marked first: the watcher checks it before each request it starts, and
        # after, so a request started meanwhile is cancelled too.
        self._cancelling.add((session_id, event_id))
        if runtime_store is None or await runtime_store.has_request(request_id):
            await self._cancel_tree(request_id)
        return record

    async def answer(
        self, session_id: str, event_id: str, interaction_id: str, response: Any
    ) -> EventRecord:
        """Forward an answer to the request that asked, any of the event's
        loop. The request's errors propagate.

        Raises ``EventNotFoundError``, and ``KeyError`` when the event has no
        request yet or none of its requests has such an interaction.
        """
        record = await self._require(session_id, event_id)
        if not record.request_id:
            raise KeyError(f"interaction '{interaction_id}' not found")
        runtime_store = self._host.get_runtime_store()
        for agent_id, request_id in await self._requests(record):
            events = await runtime_store.list_request_events(request_id)
            if any(
                e.event_type == RuntimeEventType.INTERACTION_START.value
                and (e.payload or {}).get("interaction_id") == interaction_id
                for e in events
            ):
                await self._host.get_client(agent_id).post_interaction(
                    request_id, interaction_id=interaction_id, response=response
                )
                return record
        raise KeyError(f"interaction '{interaction_id}' not found")

    async def handoff_target(
        self, session_id: str, event_id: str, interaction_id: str
    ) -> tuple[str, str]:
        """``(policy_id, request_id)`` whose browser an open handoff shows.

        The request is the agent's that asked. Raises
        ``EventNotFoundError``, and ``KeyError`` unless one of the event's
        requests has that ``browser`` interaction open.
        """
        record = await self._require(session_id, event_id)
        if not record.request_id:
            raise KeyError(interaction_id)
        runtime_store = self._host.get_runtime_store()
        for _, request_id in await self._requests(record):
            events = await runtime_store.list_request_events(request_id)
            if interaction_id in pending_interactions(events):
                break
        else:
            raise KeyError(interaction_id)
        opened = next(
            dict(e.payload or {})
            for e in events
            if e.event_type == RuntimeEventType.INTERACTION_START.value
            and (e.payload or {}).get("interaction_id") == interaction_id
        )
        if opened.get("type") != "browser":
            raise KeyError(interaction_id)
        identity = await runtime_store.get_request_identity(request_id)
        if identity is None or not identity.policy_id:
            raise KeyError(interaction_id)
        return identity.policy_id, request_id

    async def _require(self, session_id: str, event_id: str) -> EventRecord:
        record = await self._store.get_event(session_id, event_id)
        if record is None:
            raise EventNotFoundError(session_id, event_id)
        return record

    # --- reading -------------------------------------------------------------

    async def describe(self, record: EventRecord) -> dict[str, Any]:
        """The event's state as the API reports it.

        A started event is ``running``, or ``waiting`` while its request has an
        open interaction; both are read from the request's log.
        """
        status = record.status
        interactions: list[dict[str, Any]] = []
        if status == STARTED and record.request_id:
            for _, request_id in await self._requests(record):
                interactions += await self._open_interactions(request_id)
            status = WAITING if interactions else RUNNING
        return {
            "session_id": record.session_id,
            "event_id": record.event_id,
            "request_id": self._request_id(record),
            "seq": record.seq,
            "status": status,
            "app_id": record.app_id,
            "source": record.source,
            "message": str(record.body.get("message") or ""),
            "agent_id": record.body.get("agent_id"),
            "metadata": record.body.get("metadata"),
            "interactions": interactions,
            "response": record.response,
            "error": record.error,
            "received_at": record.received_at,
            "started_at": record.started_at,
            "closed_at": record.closed_at,
        }

    @staticmethod
    def _request_id(record: EventRecord) -> str | None:
        """The row's request id; a queued event's is derived, as it will be."""
        if record.request_id:
            return record.request_id
        if record.status == QUEUED:
            return event_request_id(record.session_id, record.event_id)
        return None

    async def _open_interactions(self, request_id: str) -> list[dict[str, Any]]:
        runtime_store = self._host.get_runtime_store()
        if runtime_store is None:
            return []
        events = await runtime_store.list_request_events(request_id)
        opened = {
            str((e.payload or {}).get("interaction_id")): dict(e.payload or {})
            for e in events
            if e.event_type == RuntimeEventType.INTERACTION_START.value
        }
        return [
            {
                key: value
                for key, value in opened[interaction_id].items()
                if key != "attributes"
            }
            for interaction_id in pending_interactions(events)
            if interaction_id in opened
        ]

    async def follow_new(
        self,
        *,
        session_id: str | None = None,
        after_seq: int = 0,
        keepalive_seconds: float = KEEPALIVE_SECONDS,
    ) -> AsyncIterator[dict[str, Any] | None]:
        """New events, in seq order, as they arrive; None is a keepalive.

        Every session's, or only ``session_id``'s. It starts after
        ``after_seq``, so a reader that reconnects with the last seq it saw
        misses nothing. Events are reported as they were when read.
        """
        cursor = after_seq
        while True:
            # Taken before the read, so an event posted after it still wakes it.
            arrived = self._new_event
            page = await self._store.list_events(
                session_id=session_id, after_seq=cursor, limit=100
            )
            for record in page:
                cursor = record.seq
                yield await self.describe(record)
            if len(page) == 100:
                continue
            try:
                await asyncio.wait_for(arrived.wait(), keepalive_seconds)
            except asyncio.TimeoutError:
                yield None

    async def list_events(
        self,
        *,
        session_id: str | None = None,
        statuses: set[str] | None = None,
        after_seq: int = 0,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Events in seq order, filtered on the reported status."""
        row_statuses: set[str] | None = None
        if statuses is not None:
            row_statuses = {s for s in statuses if s not in (RUNNING, WAITING)}
            if statuses & {RUNNING, WAITING}:
                row_statuses.add(STARTED)
        described: list[dict[str, Any]] = []
        cursor = after_seq
        while len(described) < limit:
            page = await self._store.list_events(
                session_id=session_id,
                statuses=row_statuses,
                after_seq=cursor,
                limit=limit,
            )
            for record in page:
                state = await self.describe(record)
                if statuses is None or state["status"] in statuses:
                    described.append(state)
                    if len(described) == limit:
                        break
            if len(page) < limit:
                break
            cursor = page[-1].seq
        return described

    async def stream(
        self, session_id: str, event_id: str, *, after: int = 0
    ) -> AsyncIterator[tuple[str | None, Any, int | None]]:
        """The event's frames: ``(event name, data, seq)``; a None name is a keepalive.

        While the event is queued: one ``event.queued`` frame and keepalives.
        Once it starts: its request's frames from seq ``after``, to the end
        frame. An event cancelled while queued sends one ``event.cancelled``;
        a closed event whose request is gone sends one end frame from its row.
        """
        announced = False
        while True:
            # Taken before the read, so a change after the read still wakes it.
            changed = self._changes.setdefault(session_id, asyncio.Event())
            record = await self._require(session_id, event_id)
            if record.status == QUEUED:
                if not announced:
                    announced = True
                    yield "event.queued", await self.describe(record), None
                timeout = KEEPALIVE_SECONDS
            elif record.status == STARTED and not await self._has_request(record):
                # Started, its request about to be submitted.
                timeout = 0.5
            else:
                break
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(changed.wait(), timeout)
            if not changed.is_set() and record.status == QUEUED:
                yield None, None, None
        if record.status == CANCELLED and not record.request_id:
            yield "event.cancelled", await self.describe(record), None
            return
        if record.status in CLOSED and not await self._has_request(record):
            # Retention deleted the request; the row keeps its outcome.
            yield self._closed_frame(record)
            return
        async for frame in self._frames(record, after=after):
            name = str(frame.get("event") or "message")
            yield name, frame.get("data"), frame.get("seq")
            if name in END_FRAMES:
                return
        record = await self._require(session_id, event_id)
        if record.status in CLOSED:
            # Cancelled between two requests of its loop: no request ended it.
            yield self._closed_frame(record)

    @staticmethod
    def _closed_frame(record: EventRecord) -> tuple[str, dict[str, Any], None]:
        """A closed event's end frame, built from its row."""
        return (
            _FRAME_FOR_STATUS[record.status],
            {
                "request_id": record.request_id,
                "session_id": record.session_id,
                "event_id": record.event_id,
                "response": record.response,
                **(record.error or {}),
            },
            None,
        )

    async def _loop(self, record: EventRecord) -> list[LoopRequest]:
        """The event's requests so far, in order (``read_loop``)."""
        return await read_loop(self._host.get_runtime_store(), str(record.request_id))

    async def _requests(self, record: EventRecord) -> list[tuple[str, str]]:
        """``(agent_id, request_id)`` of the event's requests."""
        return [(r.agent_id, r.request_id) for r in await self._loop(record) if r.started]

    async def _frames(
        self, record: EventRecord, *, after: int = 0, drive: bool = False
    ) -> AsyncIterator[dict[str, Any]]:
        """The frames of the event's loop after seq ``after``, to the end frame.

        Each request's frames follow the last one's, their seqs raised by its
        ``offset``. A companion's end that handed off is left out, and an
        agent's end whose result goes back is a ``STEP_FRAMES`` frame. The
        watcher (``drive``) starts each next decision; a reader waits for it.
        """
        position = 0
        while True:
            chain = await self._loop(record)
            # Requests whose every frame the reader has are skipped.
            while position + 1 < len(chain) and after >= chain[position + 1].offset:
                position += 1
            request = chain[position]
            if not request.started:
                if drive:
                    await self._start_decision(record, request)
                elif not await self._await_decision(record, request):
                    return
            handed_on = False
            async for frame in self._host.get_client(request.agent_id).stream_response(
                request.request_id, after=max(0, after - request.offset)
            ):
                name = str(frame.get("event") or "")
                if frame.get("seq") is not None and request.offset:
                    frame = {**frame, "seq": int(frame["seq"]) + request.offset}
                if name in STEP_FRAMES and len(await self._loop(record)) > position + 1:
                    handed_on = True
                    if request.agent_id != _companion_id():
                        yield {**frame, "event": STEP_FRAMES[name]}
                    break
                yield frame
                if name in END_FRAMES:
                    return
            if not handed_on:
                return
            position += 1

    async def _start_decision(self, record: EventRecord, decision: LoopRequest) -> None:
        """Start the loop's next companion request, unless the event was cancelled."""
        key = (record.session_id, record.event_id)
        if key in self._cancelling:
            raise _CancelledBetweenRequests
        await start_decision(self._host, str(record.request_id), decision)
        self._changed(record.session_id)
        if key in self._cancelling:
            # Cancelled while it was being submitted.
            await self._cancel_tree(str(record.request_id))

    async def _await_decision(self, record: EventRecord, decision: LoopRequest) -> bool:
        """Wait until the watcher starts ``decision``; False if the event closed."""
        runtime_store = self._host.get_runtime_store()
        while True:
            # Taken before the reads, so a change after them still wakes it.
            changed = self._changes.setdefault(record.session_id, asyncio.Event())
            if await runtime_store.has_request(decision.request_id):
                return True
            if (await self._require(record.session_id, record.event_id)).status in CLOSED:
                return False
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(changed.wait(), 0.5)

    async def _has_request(self, record: EventRecord) -> bool:
        runtime_store = self._host.get_runtime_store()
        return bool(
            record.request_id
            and runtime_store is not None
            and await runtime_store.has_request(record.request_id)
        )

    # --- the watcher ---------------------------------------------------------

    async def _cancel_tree(self, request_id: str) -> None:
        """Cancel whichever request of the event's loop is running."""
        await self._host.cancel_with_children(_companion_id(), request_id)

    def _companion(self) -> Any:
        return self._host.get_client(_companion_id())

    def _changed(self, session_id: str) -> None:
        signal = self._changes.pop(session_id, None)
        if signal is not None:
            signal.set()

    def _watch(
        self,
        record: EventRecord,
        *,
        session: SessionRecord | None = None,
        policy: dict[str, Any] | None = None,
    ) -> None:
        key = (record.session_id, record.event_id)
        current = self._watchers.get(key)
        if current is not None and not current.done():
            return
        task = asyncio.get_running_loop().create_task(
            self._follow(record, session, policy),
            name=f"mash-event-{record.session_id}-{record.event_id}",
        )
        self._watchers[key] = task
        task.add_done_callback(lambda _: self._watchers.pop(key, None))

    async def _follow(
        self,
        record: EventRecord,
        session: SessionRecord | None,
        policy: dict[str, Any] | None,
    ) -> None:
        """Follow a started event's requests to the end, then close it and dequeue.

        The event's outcome is that of the request that ended its loop.
        """
        key = (record.session_id, record.event_id)
        request_id = str(record.request_id)
        delay = _RETRY_BASE_SECONDS
        while True:
            try:
                runtime_store = self._host.get_runtime_store()
                if not await runtime_store.has_request(request_id):
                    if key in self._cancelling:
                        await self._close(record, CANCELLED, None, None)
                        return
                    await self._submit(record, session, policy)
                    if key in self._cancelling:
                        # Cancelled while it was being submitted.
                        await self._cancel_tree(request_id)
                async for frame in self._frames(record, drive=True):
                    name = str(frame.get("event") or "")
                    if name in END_FRAMES:
                        data = frame.get("data") or {}
                        error = (
                            {"error": data.get("error"), "error_type": data.get("error_type")}
                            if name == "request.error"
                            else None
                        )
                        await self._compact_board(record)
                        await self._close(record, END_FRAMES[name], data.get("response"), error)
                        return
                    delay = _RETRY_BASE_SECONDS
            except asyncio.CancelledError:
                raise
            except _CancelledBetweenRequests:
                await self._compact_board(record)
                await self._close(record, CANCELLED, None, None)
                return
            except AgentRequestRefusedError as exc:
                logger.error(
                    "event %s/%s: the companion refused its request: %s",
                    record.session_id,
                    record.event_id,
                    exc,
                )
                await self._close(
                    record, FAILED, None, {"error": str(exc), "error_type": "refused"}
                )
                return
            except Exception as exc:  # noqa: BLE001 - the watcher outlives restarts
                level = logging.INFO if isinstance(exc, AgentUnavailableError) else logging.WARNING
                logger.log(
                    level,
                    "event %s/%s: following its request failed, retrying in %.1fs: %s",
                    record.session_id,
                    record.event_id,
                    delay,
                    exc,
                )
            await asyncio.sleep(delay)
            delay = min(delay * 2, _RETRY_MAX_SECONDS)

    async def _compact_board(self, record: EventRecord) -> None:
        """Have the companion summarize the board if the turn that ended filled it.

        It runs after the turn's end frame, so the reader already has the
        answer, and before the event closes, so the session's next message
        starts after the summary and no entry is written while it is made.
        A failure is logged and the next turn's end tries again.
        """
        try:
            await self._companion().compact_session(record.session_id, reason="auto")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the event closes either way
            logger.warning(
                "event %s/%s: summarizing the board failed: %s",
                record.session_id,
                record.event_id,
                exc,
            )

    async def _submit(
        self,
        record: EventRecord,
        session: SessionRecord | None,
        policy: dict[str, Any] | None,
    ) -> None:
        """Submit the event's request; idempotent on its request id."""
        if session is None:
            session = await self._store.get_session(record.session_id)
            if session is None:
                raise AgentClientError(f"session '{record.session_id}' not found")
        body = record.body
        await self._host.submit_request(
            message=str(body.get("message") or ""),
            session_id=record.session_id,
            app_id=record.app_id,
            policy_id=session.policy_id,
            policy=policy,
            structured_output=body.get("structured_output"),
            context=body.get("context"),
            metadata=body.get("metadata"),
            request_id=str(record.request_id),
            traceparent=body.get("traceparent"),
            tracestate=body.get("tracestate"),
            source=record.source,
            route_to=body.get("agent_id"),
        )

    async def _close(
        self, record: EventRecord, status: str, response: Any, error: Any
    ) -> None:
        await self._store.close_event(
            record.session_id, record.event_id, status=status, response=response, error=error
        )
        self._cancelling.discard((record.session_id, record.event_id))
        self._changed(record.session_id)
        await self.dequeue(record.session_id)
