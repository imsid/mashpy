"""The companion's loop: the chain of requests one message runs as.

    companion request -> agent request -> companion request -> agent request

The companion decides which agent works next and ends; no request waits for
another. An agent's request whose decision was ``final``, or a companion
request that answered, ends the loop with the reply. After any other agent
request, finished or failed, the companion decides again in a new request.

Every id is derived from the first companion request's, ``root_request_id``:
an agent's from the decision that started it (``routed_request_id``), and
decision ``n``'s from the root and ``n`` (``decision_request_id``). So the
chain is read back from the requests' events alone, and starting a step twice
returns the request already there.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from mash.runtime.engine.route import decision_request_id
from mash.runtime.events import RuntimeEventType
from mash.runtime.events.types import EndStatus

if TYPE_CHECKING:
    from mash.runtime.host.host import Host


@dataclass(frozen=True)
class LoopRequest:
    """One request of the chain.

    ``step`` is the decision it is or came from, from 1. ``offset`` is the sum
    of the end seqs of the requests before it: the event's frames are numbered
    on by it. ``started`` is False for a decision that is due and has no
    request yet; only the last of a chain can be.
    """

    agent_id: str
    request_id: str
    step: int
    offset: int = 0
    started: bool = True


async def read_loop(runtime_store: Any, root_request_id: str) -> list[LoopRequest]:
    """The loop's requests so far, in order, from their events."""
    from mash.agents.companion import COMPANION_AGENT_ID

    current = LoopRequest(COMPANION_AGENT_ID, root_request_id, 1)
    chain = [current]
    final = True
    while runtime_store is not None:
        events = await runtime_store.list_request_events(current.request_id)
        end = next(
            (e for e in events if e.event_type == RuntimeEventType.INVOKE_AGENT_END.value),
            None,
        )
        if end is None:
            break
        payload = end.payload or {}
        status = payload.get("status")
        offset = current.offset + int(end.request_seq or 0)
        if current.agent_id == COMPANION_AGENT_ID:
            routed = ((payload.get("response") or {}).get("metadata") or {}).get("routed")
            if status != EndStatus.OK.value or not isinstance(routed, dict):
                break
            final = bool(routed.get("final", True))
            current = LoopRequest(
                str(routed["agent_id"]), str(routed["request_id"]), current.step, offset
            )
        else:
            if final or status == EndStatus.CANCELLED.value:
                break
            step = current.step + 1
            request_id = decision_request_id(root_request_id, step)
            started = await runtime_store.has_request(request_id)
            current = LoopRequest(COMPANION_AGENT_ID, request_id, step, offset, started)
        chain.append(current)
        if not current.started:
            break
    return chain


async def start_decision(host: "Host", root_request_id: str, decision: LoopRequest) -> None:
    """Start the companion's next decision, with the first request's message,
    app, policy snapshot and caller fields. Idempotent on its request id."""
    runtime_store = host.get_runtime_store()
    events = await runtime_store.list_request_events(root_request_id)
    accepted = next(
        e for e in events if e.event_type == RuntimeEventType.INVOKE_AGENT_START.value
    )
    payload = accepted.payload or {}
    metadata = dict(payload.get("request_metadata") or {})
    await host.submit_request(
        message=str(payload.get("message") or ""),
        session_id=str(payload.get("initial_session_id") or accepted.session_id),
        app_id=metadata["app_id"],
        policy_id=metadata["policy_id"],
        policy=metadata["policy"],
        context=metadata.get("context"),
        metadata=metadata.get("metadata"),
        request_id=decision.request_id,
        traceparent=payload.get("traceparent"),
        tracestate=payload.get("tracestate"),
        source=metadata.get("source"),
        loop={"root_request_id": root_request_id, "step": decision.step},
    )


async def finish_loop(host: "Host", root_request_id: str) -> LoopRequest:
    """Drive a loop no event follows to its end; the request that ended it.

    For a caller that submits to the companion itself, such as an eval. An
    event's watcher drives its own.
    """
    while True:
        chain = await read_loop(host.get_runtime_store(), root_request_id)
        last = chain[-1]
        if not last.started:
            await start_decision(host, root_request_id, last)
        async for frame in host.get_client(last.agent_id).stream_response(last.request_id):
            if frame.get("event") in ("request.completed", "request.error", "request.cancelled"):
                break
        else:
            await asyncio.sleep(0.1)
            continue
        after = await read_loop(host.get_runtime_store(), root_request_id)
        if after[-1].request_id == last.request_id:
            return last


__all__ = ["LoopRequest", "finish_loop", "read_loop", "start_decision"]
