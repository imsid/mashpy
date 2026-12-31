from __future__ import annotations

import asyncio
import dataclasses
import time
from dataclasses import dataclass
from typing import Any, Sequence

import pytest

from mash.memory.store import BOARD_SUMMARY
from mash.runtime import Host
from mash.testing.agents import LocalAgentProvider
from mash.otel import semconv
from mash.runtime.events.types import (
    FeedbackRecord,
    RequestIdentity,
    RequestStatus,
    RuntimeEvent,
    RuntimeEventType,
    accepted_request,
    accepted_app_id,
    accepted_policy_id,
    event_attributes,
    usage_totals,
)
from mash.workflows.store import WorkflowStepEventRecord


def _trace_status(trace_events: list[RuntimeEvent]) -> str:
    """Latest lifecycle event wins, mirroring the Postgres rollup."""
    by_status = {"ok": "completed", "error": "error", "cancelled": "cancelled"}
    for event in sorted(
        trace_events,
        key=lambda item: (float(item.created_at), int(item.event_id)),
        reverse=True,
    ):
        if event.event_type == RuntimeEventType.INVOKE_AGENT_END.value:
            return by_status.get((event.payload or {}).get("status"), "in_progress")
    return "in_progress"


def _event_tokens(event: RuntimeEvent) -> int:
    """Input+output tokens on one chat.end, mirroring the Postgres token SUM."""
    if event.event_type != RuntimeEventType.CHAT_END.value:
        return 0
    usage = semconv.token_usage(event_attributes(event.payload))
    return usage["input"] + usage["output"]


def _event_decision_tokens(event: RuntimeEvent) -> int:
    """Input tokens of a decision model's chat.end, mirroring the Postgres rollup."""
    if event.event_type != RuntimeEventType.CHAT_END.value:
        return 0
    return semconv.decision_tokens(event_attributes(event.payload))


_SEED_LIFECYCLE = {
    RuntimeEventType.INVOKE_AGENT_START.value: RequestStatus.RUNNING,
}
_END_LIFECYCLE = {
    "ok": RequestStatus.COMPLETED,
    "error": RequestStatus.FAILED,
    "cancelled": RequestStatus.CANCELLED,
}


def seed_lifecycle(event_type: str, status: str | None = None) -> RequestStatus | None:
    """Lifecycle marker for a hand-seeded event, by type (and an end's status).

    Production code sets ``RuntimeEvent.lifecycle`` explicitly at each emit
    site — that is the point of the field. Tests that fabricate lifecycle
    events directly need the same marker, so this maps it once for seeding
    rather than repeating the pairing in every test.
    """
    if event_type == RuntimeEventType.INVOKE_AGENT_END.value:
        return _END_LIFECYCLE.get(status or "ok")
    return _SEED_LIFECYCLE.get(event_type)


@dataclass
class _RequestState:
    """Mirror of the Postgres ``runtime_request`` projection."""

    status: RequestStatus
    terminal_seq: int | None
    agent_id: str | None = None
    app_id: str | None = None
    policy_id: str | None = None
    session_id: str | None = None
    started_by: str = "user"
    started_at: float | None = None
    parent_request_id: str | None = None
    updated_at: float = 0.0
    recoveries: int = 0


class _TestRuntimeStore:
    def __init__(self, _database_url: str) -> None:
        self._events: list[RuntimeEvent] = []
        self._events_by_request: dict[str, list[RuntimeEvent]] = {}
        self._lock = asyncio.Lock()
        self._request_waiters: dict[str, set[asyncio.Event]] = {}
        self._feedback: list[FeedbackRecord] = []
        self._request_state: dict[str, _RequestState] = {}

    async def open(self) -> None:
        return None

    async def close(self) -> None:
        self._events.clear()
        self._events_by_request.clear()
        self._request_state.clear()

    async def check_connection_budget(self, *, processes: int) -> None:
        del processes

    async def append_event(self, event: RuntimeEvent) -> RuntimeEvent:
        async with self._lock:
            request_events = (
                self._events_by_request.setdefault(event.request_id, [])
                if event.request_id
                else None
            )
            if event.request_id and event.dedupe_key and request_events is not None:
                for existing in request_events:
                    if existing.dedupe_key == event.dedupe_key:
                        # Project the state even on a dedupe hit, as the
                        # loader does.
                        self._project_lifecycle(event, existing.request_seq)
                        return existing
            stored = RuntimeEvent(
                event_id=len(self._events) + 1,
                request_id=event.request_id,
                request_seq=(
                    len(request_events) + 1 if request_events is not None else None
                ),
                trace_id=event.trace_id,
                agent_id=event.agent_id,
                session_id=event.session_id,
                host_id=event.host_id,
                workflow_id=event.workflow_id,
                workflow_run_id=event.workflow_run_id,
                event_type=event.event_type,
                loop_index=event.loop_index,
                step_key=event.step_key,
                dedupe_key=event.dedupe_key,
                payload=dict(event.payload or {}),
                created_at=float(event.created_at),
            )
            self._events.append(stored)
            if request_events is not None:
                request_events.append(stored)
            self._project_lifecycle(event, stored.request_seq)
        self._wake_waiters(event.request_id)
        return stored

    def _project_lifecycle(
        self, event: RuntimeEvent, request_seq: int | None
    ) -> None:
        """Mirror of the loader's runtime_request upsert. Call under the lock."""
        if event.lifecycle is None or not event.request_id:
            return
        status = RequestStatus(event.lifecycle)
        previous = self._request_state.get(event.request_id)
        start = accepted_request(event)
        if previous is not None:
            state = previous
        else:
            state = _RequestState(status=status, terminal_seq=None)
            if start is not None:
                state.session_id = start.session_id
                state.started_by = start.started_by
                state.started_at = start.started_at
                state.parent_request_id = start.parent_request_id
        state.status = status
        state.terminal_seq = request_seq if status.terminal else None
        state.updated_at = float(event.created_at)
        state.agent_id = state.agent_id or event.agent_id
        state.app_id = state.app_id or accepted_app_id(event)
        state.policy_id = state.policy_id or accepted_policy_id(event)
        if start is not None:
            state.session_id = state.session_id or start.session_id
            state.started_at = (
                state.started_at if state.started_at is not None else start.started_at
            )
            state.parent_request_id = (
                state.parent_request_id or start.parent_request_id
            )
        self._request_state[event.request_id] = state

    def _request_record(self, request_id: str, state: _RequestState) -> dict[str, Any]:
        accepted = next(
            (
                e
                for e in self._events_by_request.get(request_id, ())
                if e.event_type == RuntimeEventType.INVOKE_AGENT_START.value
            ),
            None,
        )
        return {
            "request_id": request_id,
            "agent_id": state.agent_id,
            "app_id": state.app_id,
            "policy_id": state.policy_id,
            "session_id": state.session_id,
            "message": str((accepted.payload or {}).get("message") or "")
            if accepted is not None
            else "",
            "status": state.status.value,
            "started_by": state.started_by,
            "parent_request_id": state.parent_request_id,
            "started_at": state.started_at,
        }

    async def list_session_requests(
        self,
        session_id: str,
        *,
        status: str | None = None,
        started_by: str | None = None,
    ) -> list[dict[str, Any]]:
        async with self._lock:
            records = [
                self._request_record(request_id, state)
                for request_id, state in self._request_state.items()
                if state.session_id == session_id
                and (status is None or state.status.value == status)
                and (started_by is None or state.started_by == started_by)
            ]
        records.sort(key=lambda r: r["request_id"])
        records.sort(key=lambda r: r["started_at"] or 0.0, reverse=True)
        return records

    async def list_child_requests(
        self,
        parent_request_id: str,
        *,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        async with self._lock:
            records = [
                self._request_record(request_id, state)
                for request_id, state in self._request_state.items()
                if state.parent_request_id == parent_request_id
                and (status is None or state.status.value == status)
            ]
        records.sort(key=lambda r: (r["started_at"] or 0.0, r["request_id"]))
        return records

    async def list_request_events(
        self,
        request_id: str,
        *,
        after_seq: int = 0,
    ) -> list[RuntimeEvent]:
        async with self._lock:
            events = list(self._events_by_request.get(request_id, ()))
        return [
            event
            for event in events
            if int(event.request_seq or 0) > int(after_seq)
        ]

    async def list_events(
        self,
        agent_id: str,
        *,
        session_id: str | None = None,
        trace_id: str | None = None,
        workflow_run_id: str | None = None,
        event_type_prefix: str | None = None,
        after_event_id: int = 0,
        limit: int | None = None,
    ) -> list[RuntimeEvent]:
        async with self._lock:
            events = list(self._events)
        filtered = [
            event
            for event in events
            if event.agent_id == agent_id
            and event.event_id > int(after_event_id)
            and (session_id is None or event.session_id == session_id)
            and (trace_id is None or event.trace_id == trace_id)
            and (workflow_run_id is None or event.workflow_run_id == workflow_run_id)
            and (event_type_prefix is None or event.event_type.startswith(event_type_prefix))
        ]
        if limit is not None:
            return filtered[-max(1, int(limit)) :]
        return filtered

    async def has_request(self, request_id: str) -> bool:
        async with self._lock:
            return request_id in self._events_by_request

    async def is_request_terminal(self, request_id: str) -> bool:
        async with self._lock:
            state = self._request_state.get(request_id)
        return state is not None and state.terminal_seq is not None

    async def get_request_lifecycle(self, request_id: str) -> RequestStatus | None:
        async with self._lock:
            state = self._request_state.get(request_id)
        return state.status if state is not None else None

    async def list_running_requests(self, agent_id: str) -> list[str]:
        async with self._lock:
            return [
                request_id
                for request_id, state in self._request_state.items()
                if state.agent_id == agent_id and state.status is RequestStatus.RUNNING
            ]

    async def count_recovery(self, request_id: str) -> int:
        async with self._lock:
            state = self._request_state.get(request_id)
            if state is None:
                return 0
            state.recoveries += 1
            return state.recoveries

    async def get_other_session_policy(self, session_id: str, policy_id: str) -> str | None:
        async with self._lock:
            for state in self._request_state.values():
                if (
                    state.session_id == session_id
                    and state.policy_id is not None
                    and state.policy_id != policy_id
                ):
                    return state.policy_id
        return None

    async def get_request_identity(self, request_id: str) -> RequestIdentity | None:
        async with self._lock:
            state = self._request_state.get(request_id)
            accepted = next(
                (
                    e
                    for e in self._events_by_request.get(request_id, ())
                    if e.event_type == RuntimeEventType.INVOKE_AGENT_START.value
                ),
                None,
            )
        if state is None or state.agent_id is None:
            return None
        policy = ((accepted.payload or {}).get("request_metadata") or {}).get("policy") if accepted else None
        return RequestIdentity(
            agent_id=state.agent_id,
            app_id=state.app_id,
            policy_id=state.policy_id,
            policy=dict(policy) if isinstance(policy, dict) else None,
            session_id=state.session_id,
            parent_request_id=state.parent_request_id,
        )

    async def read_request_stream(
        self,
        request_id: str,
        *,
        after_seq: int = 0,
    ) -> tuple[list[RuntimeEvent], bool]:
        async with self._lock:
            stored = list(self._events_by_request.get(request_id, ()))
            state = self._request_state.get(request_id)
        events = [e for e in stored if int(e.request_seq or 0) > int(after_seq)]
        # Terminality bounded by the prefix returned, mirroring the loader.
        bound = int(events[-1].request_seq or 0) if events else int(after_seq)
        terminal = (
            state is not None
            and state.terminal_seq is not None
            and state.terminal_seq <= bound
        )
        return events, terminal

    async def get_request_id_for_trace(
        self,
        trace_id: str,
        *,
        agent_id: str | None = None,
    ) -> str | None:
        async with self._lock:
            events = list(self._events)
        for event in events:
            if event.trace_id != trace_id or not event.request_id:
                continue
            if agent_id is not None and event.agent_id != agent_id:
                continue
            return str(event.request_id)
        return None

    async def append_feedback(self, feedback: FeedbackRecord) -> FeedbackRecord:
        async with self._lock:
            stored = FeedbackRecord(
                feedback_id=len(self._feedback) + 1,
                feedback_type=feedback.feedback_type,
                message=feedback.message,
                agent_id=feedback.agent_id,
                host_id=feedback.host_id,
                session_id=feedback.session_id,
                request_id=feedback.request_id,
                trace_id=feedback.trace_id,
                context=dict(feedback.context or {}),
                created_at=float(feedback.created_at),
            )
            self._feedback.append(stored)
        return stored

    async def list_feedback(
        self,
        agent_id: str,
        *,
        after: float,
        before: float | None = None,
        feedback_type: str | None = None,
        session_id: str | None = None,
        q: str | None = None,
        limit: int | None = None,
    ) -> list[FeedbackRecord]:
        async with self._lock:
            records = list(self._feedback)
        query_term = (q or "").strip().lower()
        filtered = [
            record
            for record in records
            if record.agent_id == agent_id
            and record.created_at > float(after)
            and (before is None or record.created_at < float(before))
            and (feedback_type is None or record.feedback_type == feedback_type)
            and (session_id is None or record.session_id == session_id)
            and (not query_term or query_term in record.message.lower())
        ]
        filtered.sort(key=lambda item: (item.created_at, item.feedback_id), reverse=True)
        if limit is not None:
            return filtered[: max(1, int(limit))]
        return filtered

    async def list_request_ends(
        self, *, after_event_id: int = 0, limit: int = 500
    ) -> list[RuntimeEvent]:
        async with self._lock:
            ends = [
                e
                for e in self._events
                if e.event_id > int(after_event_id)
                and e.event_type == RuntimeEventType.INVOKE_AGENT_END.value
            ]
        return sorted(ends, key=lambda e: e.event_id)[: max(1, int(limit))]

    async def get_export_cursor(self, name: str) -> int | None:
        return getattr(self, "_export_cursors", {}).get(name)

    async def latest_event_id(self) -> int:
        async with self._lock:
            return max((e.event_id for e in self._events), default=0)

    async def set_export_cursor(self, name: str, event_id: int) -> None:
        cursors = getattr(self, "_export_cursors", None)
        if cursors is None:
            cursors = self._export_cursors = {}
        cursors[name] = max(int(cursors.get(name, 0)), int(event_id))

    async def get_latest_trace(
        self,
        agent_id: str,
        session_id: str,
    ) -> dict[str, Any] | None:
        traces = await self.list_recent_traces(agent_id, session_id=session_id, limit=1)
        return traces[0] if traces else None

    async def list_recent_traces(
        self,
        agent_id: str | None = None,
        *,
        session_id: str | None = None,
        status: str | None = None,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        async with self._lock:
            events = list(self._events)
        grouped: dict[tuple[str, str | None], list[RuntimeEvent]] = {}
        for event in events:
            if (agent_id is not None and event.agent_id != agent_id) or event.trace_id is None:
                continue
            if session_id is not None and event.session_id != session_id:
                continue
            grouped.setdefault((event.trace_id, event.session_id), []).append(event)
        summaries: list[dict[str, Any]] = []
        for (trace_id_value, session_id_value), trace_events in grouped.items():
            trace_events.sort(key=lambda item: item.event_id)
            summaries.append(
                {
                    "trace_id": trace_id_value,
                    "request_id": next(
                        (e.request_id for e in trace_events if e.request_id), None
                    ),
                    "session_id": session_id_value,
                    "host_id": next(
                        (e.host_id for e in trace_events if e.host_id), None
                    ),
                    "agent_id": next(
                        (e.agent_id for e in trace_events if e.agent_id), None
                    ),
                    "workflow_id": next(
                        (e.workflow_id for e in trace_events if e.workflow_id), None
                    ),
                    "workflow_run_id": next(
                        (e.workflow_run_id for e in trace_events if e.workflow_run_id),
                        None,
                    ),
                    "event_count": len(trace_events),
                    "total_tokens": sum(_event_tokens(e) for e in trace_events),
                    "decision_tokens": sum(_event_decision_tokens(e) for e in trace_events),
                    "started_at": float(trace_events[0].created_at),
                    "latest_event_at": float(trace_events[-1].created_at),
                    "latest_event_id": int(trace_events[-1].event_id),
                    "status": _trace_status(trace_events),
                }
            )
        if status is not None:
            summaries = [item for item in summaries if item["status"] == status]
        summaries.sort(
            key=lambda item: (item["latest_event_at"], item["latest_event_id"]),
            reverse=True,
        )
        return summaries[: max(1, int(limit))]

    async def list_recent_messages(
        self, session_id: str, *, limit: int = 5
    ) -> list[dict[str, Any]]:
        from mash.runtime.events.store.postgres.loaders import group_messages

        requests = [r for r in reversed(await self.list_session_requests(session_id))]
        roots = [r for r in requests if not r["parent_request_id"]][::-1][:limit]
        rows = []
        for root in roots:
            for r in requests:
                if root["request_id"] not in (r["request_id"], r["parent_request_id"]):
                    continue
                events = self._events_by_request[r["request_id"]]
                ends = [e for e in events if e.event_type == "invoke_agent.end"]
                row = {
                    **r,
                    "root_request_id": root["request_id"],
                    "event_status": None,
                    "trace_id": events[0].trace_id,
                    "status": {"failed": "error", "running": "in_progress"}.get(
                        r["status"], r["status"]
                    ),
                    "ended_at": ends[0].created_at if ends else None,
                    "latest_event_at": events[-1].created_at,
                    "step_count": sum(e.event_type == "mash.step.end" for e in events),
                    "tool_call_count": sum(e.event_type == "execute_tool.end" for e in events),
                    "tool_error_count": 0,
                    **dict.fromkeys(
                        ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"), 0
                    ),
                }
                rows.append(row)
        return group_messages(rows)

    async def session_usage(self, session_id: str) -> dict[str, Any]:
        async with self._lock:
            states = dict(self._request_state)
            events = list(self._events)
        tree = {rid for rid, state in states.items() if state.session_id == session_id}
        while True:
            more = {
                rid
                for rid, state in states.items()
                if state.parent_request_id in tree and rid not in tree
            }
            if not more:
                break
            tree |= more
        agents: dict[str, dict[str, Any]] = {}

        def row(agent_id: str) -> dict[str, Any]:
            return agents.setdefault(
                agent_id,
                {
                    "agent_id": agent_id,
                    "models": [],
                    "request_count": 0,
                    "routed_count": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                    "decision_tokens": 0,
                },
            )

        for rid in tree:
            state = states[rid]
            key = "routed_count" if state.parent_request_id else "request_count"
            row(state.agent_id or "")[key] += 1
        for event in events:
            if event.request_id not in tree:
                continue
            if event.event_type != RuntimeEventType.CHAT_END.value:
                continue
            entry = row(states[event.request_id].agent_id or "")
            attributes = event_attributes(event.payload)
            usage = semconv.token_usage(attributes)
            entry["input_tokens"] += usage["input"]
            entry["output_tokens"] += usage["output"]
            entry["cache_read_tokens"] += usage["cache_read"]
            entry["cache_write_tokens"] += usage["cache_write"]
            entry["decision_tokens"] += semconv.decision_tokens(attributes)
            model = attributes.get(semconv.GEN_AI_REQUEST_MODEL)
            if model and model not in entry["models"]:
                entry["models"] = sorted([*entry["models"], str(model)])
        return usage_totals(list(agents.values()))

    async def list_sessions(
        self,
        *,
        agent_id: str | None = None,
        workflow_id: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        async with self._lock:
            events = list(self._events)
        by_session: dict[str, list[RuntimeEvent]] = {}
        for event in events:
            if event.session_id is None:
                continue
            by_session.setdefault(event.session_id, []).append(event)


        sessions: list[dict[str, Any]] = []
        for session_id, session_events in by_session.items():
            ordered = sorted(session_events, key=lambda e: (e.created_at, e.event_id))
            owner = next((e.agent_id for e in ordered if e.agent_id), None)
            agent_ids = sorted({e.agent_id for e in ordered if e.agent_id})
            workflow_ids = sorted({e.workflow_id for e in ordered if e.workflow_id})
            # Participant semantics: match any agent that logged in the session.
            if agent_id is not None and agent_id not in agent_ids:
                continue
            if workflow_id is not None and workflow_id not in workflow_ids:
                continue
            trace_ids = {e.trace_id for e in ordered if e.trace_id is not None}
            sessions.append(
                {
                    "session_id": session_id,
                    "owner_agent_id": owner,
                    "agent_ids": agent_ids,
                    "workflow_ids": workflow_ids,
                    "host_id": next((e.host_id for e in ordered if e.host_id), None),
                    "started_at": float(ordered[0].created_at),
                    "latest_event_at": float(ordered[-1].created_at),
                    "trace_count": len(trace_ids),
                    "total_tokens": sum(_event_tokens(e) for e in session_events),
                    "decision_tokens": sum(
                        _event_decision_tokens(e) for e in session_events
                    ),
                }
            )
        sessions.sort(key=lambda s: (s["latest_event_at"], s["session_id"]), reverse=True)
        total = len(sessions)
        if limit is not None:
            sessions = sessions[: max(1, int(limit))]
        return {"sessions": sessions, "total": total}

    def register_request_waiter(self, request_id: str) -> asyncio.Event:
        event = asyncio.Event()
        self._request_waiters.setdefault(request_id, set()).add(event)
        return event

    def unregister_request_waiter(
        self, request_id: str, event: asyncio.Event
    ) -> None:
        waiters = self._request_waiters.get(request_id)
        if waiters:
            waiters.discard(event)
            if not waiters:
                del self._request_waiters[request_id]

    def _wake_waiters(self, request_id: str | None) -> None:
        if request_id:
            for ev in self._request_waiters.get(request_id, ()):
                ev.set()


class _TestMemoryStore:
    """Minimal in-memory MemoryStore for tests; accepts a database_url constructor."""

    def __init__(self, _database_url: str) -> None:
        self._turns: list[dict[str, Any]] = []
        self._logs: list[dict[str, Any]] = []

    async def open(self) -> None:
        pass

    async def close(self) -> None:
        self._turns.clear()
        self._logs.clear()

    async def save_logs(self, logs: list[dict[str, Any]]) -> None:
        self._logs.extend(logs)

    async def get_logs(
        self,
        agent_id: str,
        session_id: str | None = None,
        trace_id: str | None = None,
        limit: int | None = None,
        after_log_id: int | None = None,
    ) -> list[dict[str, Any]]:
        del after_log_id
        rows = [
            r for r in self._logs
            if r.get("agent_id") == agent_id
            and (session_id is None or r.get("session_id") == session_id)
            and (trace_id is None or r.get("trace_id") == trace_id)
        ]
        if limit is not None:
            rows = rows[-limit:]
        return rows

    async def get_latest_log_trace(
        self, agent_id: str, session_id: str
    ) -> dict[str, Any] | None:
        del agent_id, session_id
        return None

    async def list_recent_log_traces(
        self, agent_id: str, session_id: str, limit: int = 5
    ) -> list[dict[str, Any]]:
        del agent_id, session_id, limit
        return []

    async def append_entry(
        self,
        trace_id: str,
        session_id: str,
        agent_id: str,
        user_message: str,
        agent_response: str,
        signals: dict[str, Any],
        context_tokens: int,
        metadata: dict[str, Any] | None = None,
        *,
        tokens: int = 0,
        workflow_id: str | None = None,
        workflow_run_id: str | None = None,
        task_id: str | None = None,
        app_id: str | None = None,
    ) -> int:
        for t in self._turns:
            if t["trace_id"] == trace_id:
                return t["seq"]
        last = await self.last_entry(session_id)
        is_summary = (metadata or {}).get("type") == BOARD_SUMMARY
        seq = (last["seq"] if last else 0) + 1
        self._turns.append(
            {
                "trace_id": trace_id,
                "session_id": session_id,
                "seq": seq,
                "agent_id": agent_id,
                "user_message": user_message,
                "agent_response": agent_response,
                "signals": signals,
                "context_tokens": context_tokens,
                "tokens": int(tokens),
                "board_tokens": int(tokens)
                + (0 if is_summary or last is None else last["board_tokens"]),
                "metadata": metadata or {},
                "workflow_id": workflow_id,
                "workflow_run_id": workflow_run_id,
                "task_id": task_id,
                "app_id": app_id,
                "created_at": time.time(),
            }
        )
        return seq

    @staticmethod
    def _entry(t: dict[str, Any]) -> dict[str, Any]:
        return {
            "trace_id": t["trace_id"],
            "session_id": t["session_id"],
            "seq": t["seq"],
            "agent_id": t["agent_id"],
            "user_message": t.get("user_message", ""),
            "agent_response": t.get("agent_response", ""),
            "tokens": t.get("tokens", 0),
            "board_tokens": t.get("board_tokens", 0),
            "metadata": t.get("metadata") or {},
            "created_at": float(t.get("created_at") or 0.0),
        }

    async def read_entries(
        self,
        session_id: str,
        *,
        after: int | None = None,
        before: int | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        rows = sorted(
            (
                t
                for t in self._turns
                if t["session_id"] == session_id
                and (after is None or t["seq"] > after)
                and (before is None or t["seq"] < before)
            ),
            key=lambda t: t["seq"],
        )
        if limit is not None:
            rows = rows[-limit:] if after is None and before is not None else rows[:limit]
        return [self._entry(t) for t in rows]

    async def search_entries(
        self, session_id: str, query: str, *, limit: int = 10
    ) -> list[dict[str, Any]]:
        words = [w.lower() for w in query.split() if w]
        if not words:
            return []
        hits = []
        for t in sorted(self._turns, key=lambda t: -t["seq"]):
            if t["session_id"] != session_id:
                continue
            text = f"{t.get('user_message', '')}\n{t.get('agent_response', '')}"
            matched = sum(w in text.lower() for w in set(words))
            if matched:
                hits.append(
                    (matched, {
                        "trace_id": t["trace_id"],
                        "session_id": session_id,
                        "seq": t["seq"],
                        "agent_id": t["agent_id"],
                        "snippet": text[:200],
                        "metadata": t.get("metadata") or {},
                        "created_at": float(t.get("created_at") or 0.0),
                    })
                )
        # The sort is stable, so equal matches stay newest first.
        hits.sort(key=lambda hit: -hit[0])
        return [hit for _, hit in hits[:limit]]

    async def last_entry(self, session_id: str) -> dict[str, Any] | None:
        rows = [t for t in self._turns if t["session_id"] == session_id]
        return self._entry(max(rows, key=lambda t: t["seq"])) if rows else None

    async def read_board(
        self, session_id: str, *, up_to: int | None = None
    ) -> list[dict[str, Any]]:
        rows = await self.read_entries(
            session_id, before=None if up_to is None else up_to + 1
        )
        start = max(
            (e["seq"] for e in rows if e["metadata"].get("type") == BOARD_SUMMARY), default=0
        )
        return [e for e in rows if e["seq"] >= start]

    async def get_turns(
        self,
        session_id: str,
        agent_id: str,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        rows = [
            {
                "trace_id": t["trace_id"],
                "user_message": t.get("user_message", ""),
                "agent_response": t.get("agent_response", ""),
                "context_tokens": t.get("context_tokens", 0),
                "signals": t.get("signals") or {},
                "metadata": t.get("metadata") or {},
                "created_at": float(t.get("created_at") or 0.0),
            }
            for t in self._turns
            if t["session_id"] == session_id and t["agent_id"] == agent_id
        ]
        if limit is not None:
            rows = rows[-limit:]
        return rows

    async def get_turn(
        self, trace_id: str, agent_id: str, session_id: str | None = None
    ) -> dict[str, Any] | None:
        for t in self._turns:
            if (
                t["trace_id"] == trace_id
                and t["agent_id"] == agent_id
                and (session_id is None or t["session_id"] == session_id)
            ):
                return {
                    "trace_id": t["trace_id"],
                    "session_id": t["session_id"],
                    "user_message": t.get("user_message", ""),
                    "agent_response": t.get("agent_response", ""),
                    "metadata": t.get("metadata") or {},
                    "created_at": float(t.get("created_at") or 0.0),
                }
        return None

    def _app_turns(self, app_id: str, after: float = 0.0) -> list[dict[str, Any]]:
        rows = [
            t
            for t in self._turns
            if t.get("app_id") == app_id
            and t.get("workflow_id") is None
            and (t.get("metadata") or {}).get("type")
            not in ("failed_request", "cancelled_request")
            and (t.get("metadata") or {}).get("source") != "workflow"
            and float(t.get("created_at") or 0.0) > after
        ]
        return sorted(rows, key=lambda t: (float(t.get("created_at") or 0.0), t["trace_id"]))

    async def list_app_turns(
        self, app_id: str, *, after: float = 0.0, limit: int = 200
    ) -> list[dict[str, Any]]:
        return [
            {
                "trace_id": t["trace_id"],
                "session_id": t["session_id"],
                "agent_id": t["agent_id"],
                "user_message": t.get("user_message", ""),
                "agent_response": t.get("agent_response", ""),
                "created_at": float(t.get("created_at") or 0.0),
                "root_request_id": (t.get("metadata") or {}).get("root_request_id"),
            }
            for t in self._app_turns(app_id, after)[:limit]
        ]

    async def list_app_messages(
        self, app_id: str, *, through: float, limit: int = 200
    ) -> list[dict[str, Any]]:
        rows = [t for t in self._app_turns(app_id) if float(t["created_at"]) <= through]
        keys = ("trace_id", "session_id", "agent_id", "user_message", "created_at")
        return [
            {
                **{key: t[key] for key in keys},
                "root_request_id": (t.get("metadata") or {}).get("root_request_id"),
            }
            for t in rows[-limit:]
        ]

    async def count_app_turns(self, app_id: str, *, after: float = 0.0) -> int:
        return len(self._app_turns(app_id, after))

    async def list_workflow_turns(
        self,
        agent_id: str,
        *,
        workflow_id: str,
        workflow_run_id: str | None = None,
        start_time: float | None = None,
        end_time: float | None = None,
        limit: int | None = None,
        offset: int = 0,
        sort_desc: bool = True,
    ) -> list[dict[str, Any]]:
        del start_time, end_time
        rows = [
            t for t in self._turns
            if t["agent_id"] == agent_id
            and t.get("workflow_id") == workflow_id
            and (workflow_run_id is None or t.get("workflow_run_id") == workflow_run_id)
        ]
        if sort_desc:
            rows = list(reversed(rows))
        rows = rows[offset:]
        if limit is not None:
            rows = rows[:limit]
        return rows

    async def get_session_signals(
        self, session_id: str, agent_id: str, limit: int | None = None
    ) -> list[dict[str, Any]]:
        rows = [
            {
                "trace_id": t["trace_id"],
                "created_at": 0.0,
                "signals": t.get("signals") or {},
            }
            for t in self._turns
            if t["session_id"] == session_id and t["agent_id"] == agent_id
        ]
        if limit is not None:
            rows = rows[-limit:]
        return rows

    async def list_sessions(
        self,
        agent_id: str,
        *,
        limit: int,
        app_id: str | None = None,
        session_ids: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        seen: dict[str, dict[str, Any]] = {}
        for t in self._turns:
            if t["agent_id"] != agent_id:
                continue
            if session_ids is not None and t["session_id"] not in session_ids:
                continue
            if app_id is not None and t.get("app_id") != app_id:
                continue
            row = seen.setdefault(
                t["session_id"],
                {
                    "session_id": t["session_id"],
                    "turn_count": 0,
                    "last_activity_at": 0.0,
                    "context_tokens": 0,
                    "first_message": str(t.get("user_message") or "")[:200],
                },
            )
            row["turn_count"] += 1
            if t["created_at"] >= row["last_activity_at"]:
                row["context_tokens"] = int(t["context_tokens"] or 0)
            row["last_activity_at"] = max(row["last_activity_at"], t["created_at"])
        rows = sorted(seen.values(), key=lambda r: r["session_id"])
        rows.sort(key=lambda r: r["last_activity_at"], reverse=True)
        return rows[:limit]

    async def list_board_sessions(
        self,
        *,
        limit: int,
        app_id: str | None = None,
        session_ids: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        # A conversation: a session with an entry the companion routed or wrote
        # (Postgres reads the sessions table instead).
        def _conversation(t: dict[str, Any]) -> bool:
            parent = (t.get("metadata") or {}).get("parent") or {}
            return t["agent_id"] == "companion" or parent.get("kind") == "conversation"

        conversations = {t["session_id"] for t in self._turns if _conversation(t)}
        if session_ids is not None:
            conversations &= set(session_ids)
        rows = []
        for session_id in conversations:
            entries = sorted(
                (t for t in self._turns if t["session_id"] == session_id), key=lambda t: t["seq"]
            )
            if app_id is not None and not any(t.get("app_id") == app_id for t in entries):
                continue
            rows.append(
                {
                    "session_id": session_id,
                    "turn_count": len(entries),
                    "last_activity_at": max(t["created_at"] for t in entries),
                    "context_tokens": int(entries[-1].get("board_tokens") or 0),
                    "first_message": str(entries[0].get("user_message") or "")[:200],
                }
            )
        rows.sort(key=lambda r: r["session_id"])
        rows.sort(key=lambda r: r["last_activity_at"], reverse=True)
        return rows[:limit]

    async def get_latest_session(self, agent_id: str) -> dict[str, Any] | None:
        sessions = await self.list_sessions(agent_id, limit=1)
        return sessions[0] if sessions else None

    async def get_latest_trace(
        self, agent_id: str, session_id: str
    ) -> dict[str, Any] | None:
        traces = await self.list_recent_traces(agent_id, session_id, limit=1)
        return traces[0] if traces else None

    async def list_recent_traces(
        self, agent_id: str, session_id: str, limit: int = 5
    ) -> list[dict[str, Any]]:
        rows = [
            {
                "trace_id": t["trace_id"],
                "session_id": t["session_id"],
                "user_message": t.get("user_message", ""),
                "agent_response": t.get("agent_response", ""),
                "metadata": t.get("metadata") or {},
                "created_at": 0.0,
            }
            for t in self._turns
            if t["agent_id"] == agent_id and t["session_id"] == session_id
        ]
        return list(reversed(rows))[:max(1, int(limit))]

    async def get_turn_by_ids(
        self, pairs: list[dict[str, str]], agent_id: str, app_id: str | None = None
    ) -> list[dict[str, Any]] | None:
        found = []
        for pair in pairs:
            for t in self._turns:
                if (
                    t["session_id"] == pair.get("session_id")
                    and t["trace_id"] == pair.get("trace_id")
                    and t["agent_id"] == agent_id
                    and (app_id is None or t.get("app_id") == app_id)
                ):
                    found.append(
                        {
                            "trace_id": t["trace_id"],
                            "session_id": t["session_id"],
                            "user_message": t["user_message"],
                            "agent_response": t["agent_response"],
                        }
                    )
        return found or None

    async def keyword_search(
        self,
        column: Any,
        query_term: str,
        limit: int,
        session_id: str | None = None,
        agent_id: str | None = None,
        app_id: str | None = None,
    ) -> list[dict[str, Any]]:
        col = str(column)
        term = query_term.lower()
        results = []
        for t in self._turns:
            if session_id is not None and t["session_id"] != session_id:
                continue
            if agent_id is not None and t["agent_id"] != agent_id:
                continue
            if app_id is not None and t.get("app_id") != app_id:
                continue
            text = str(t.get(col, "") or "")
            if term in text.lower():
                results.append(
                    {
                        "trace_id": t["trace_id"],
                        "session_id": t["session_id"],
                        "preview": text,
                        "score": 1.0,
                        "created_at": 0.0,
                    }
                )
        return results[:max(0, int(limit))]

    async def semantic_search(
        self,
        column: Any,
        query_term: str,
        query_embedding: list[float] | None,
        limit: int,
        session_id: str | None = None,
        agent_id: str | None = None,
        app_id: str | None = None,
    ) -> list[dict[str, Any]]:
        del column, query_term, query_embedding, limit, session_id, agent_id, app_id
        return []


def build_test_stores(
    database_url: str = "postgresql://test/runtime",
) -> tuple[_TestRuntimeStore, _TestMemoryStore]:
    """Create test-appropriate runtime and memory stores."""
    return _TestRuntimeStore(database_url), _TestMemoryStore(database_url)


class _TestWorkflowStore:
    """Minimal in-memory WorkflowStore for tests against the fake database URL."""

    _ACTIVE = ("queued", "running")

    def __init__(self, _database_url: str) -> None:
        self._runs: dict[str, Any] = {}
        self._steps: dict[tuple[str, str], Any] = {}
        self._events: list[Any] = []
        self._recoveries: dict[str, int] = {}
        self._run_waiters: dict[str, set[asyncio.Event]] = {}
        self._schedules: dict[str, Any] = {}

    async def open(self) -> None:
        pass

    def register_run_waiter(self, run_id: str) -> asyncio.Event:
        waiter = asyncio.Event()
        self._run_waiters.setdefault(run_id, set()).add(waiter)
        return waiter

    def unregister_run_waiter(self, run_id: str, waiter: asyncio.Event) -> None:
        self._run_waiters.get(run_id, set()).discard(waiter)

    def _wake_run(self, run_id: str) -> None:
        for waiter in self._run_waiters.get(run_id, ()):
            waiter.set()

    async def close(self) -> None:
        self._runs.clear()
        self._steps.clear()
        self._events.clear()
        self._schedules.clear()

    def _insert_run(self, run: Any) -> None:
        from mash.workflows.store import RunDeduplicatedError

        if run.dedup_key is not None:
            for existing in self._runs.values():
                if (
                    existing.workflow_id == run.workflow_id
                    and existing.dedup_key == run.dedup_key
                    and existing.status in self._ACTIVE
                ):
                    raise RunDeduplicatedError(existing.run_id)
        self._runs.setdefault(run.run_id, run)

    async def create_run(self, run: Any) -> None:
        self._insert_run(run)

    async def list_unfinished_runs(self, run_id_prefix: str):
        runs = [
            run
            for run in self._runs.values()
            if run.status in ("queued", "running") and run.run_id.startswith(run_id_prefix)
        ]
        return sorted(runs, key=lambda run: (run.created_at, run.run_id))

    async def count_recovery(self, run_id: str) -> int:
        self._recoveries[run_id] = self._recoveries.get(run_id, 0) + 1
        return self._recoveries[run_id]

    async def requeue_run(self, run_id: str) -> None:
        run = self._runs.get(run_id)
        if run is not None:
            run.status = "queued"
            run.error = None
            run.finished_at = None

    async def mark_run_started(self, run_id: str, started_at: float) -> bool:
        run = self._runs.get(run_id)
        if run is None or run.status not in self._ACTIVE:
            return False
        run.status = "running"
        run.started_at = run.started_at or started_at
        self._wake_run(run_id)
        return True

    async def finish_run(self, run_id: str, *, status: str, result=None, error=None, finished_at: float) -> bool:
        run = self._runs.get(run_id)
        if run is None or run.status not in self._ACTIVE:
            return False
        run.status = status
        if result is not None:
            run.result = result
        run.error = error
        run.finished_at = finished_at
        self._wake_run(run_id)
        return True

    async def upsert_step(self, step: Any) -> None:
        self._steps[(step.run_id, step.step_id)] = step

    async def append_step_event(self, *, run_id, workflow_id, step_id, event_type, at, attempt=1, payload=None) -> int:
        for existing in self._events:
            if (existing.run_id, existing.step_id, existing.attempt, existing.event_type) == (
                run_id, step_id, attempt, event_type
            ):
                return existing.seq
        seq = sum(1 for e in self._events if e.run_id == run_id and e.step_id == step_id) + 1
        self._events.append(
            WorkflowStepEventRecord(
                run_id=run_id, workflow_id=workflow_id, step_id=step_id,
                attempt=attempt, event_type=event_type, seq=seq, at=at, payload=payload or {},
            )
        )
        self._wake_run(run_id)
        return seq

    async def get_run(self, run_id: str):
        return self._runs.get(run_id)

    async def get_latest_runs(self, workflow_ids: list[str]):
        latest = {}
        for workflow_id in workflow_ids:
            runs = [
                run
                for run in self._runs.values()
                if run.workflow_id == workflow_id
            ]
            if runs:
                latest[workflow_id] = max(
                    runs, key=lambda run: (run.created_at, run.run_id)
                )
        return latest

    async def list_runs(self, workflow_id: str | None, *, status=None, start_time=None, end_time=None, limit=50, offset=0, sort_desc=True, origin_session_id=None, schedule_id=None):
        del start_time, end_time
        runs = [
            r for r in self._runs.values()
            if (workflow_id is None or r.workflow_id == workflow_id)
            and (origin_session_id is None or r.origin_session_id == origin_session_id)
            and (schedule_id is None or r.schedule_id == schedule_id)
        ]
        if status is not None:
            runs = [r for r in runs if r.status == status]
        runs.sort(key=lambda r: (r.created_at, r.run_id), reverse=sort_desc)
        return runs[offset : offset + limit]

    async def list_session_runs(self, origin_session_id: str, *, limit: int = 20):
        runs = [r for r in self._runs.values() if r.origin_session_id == origin_session_id]
        runs.sort(key=lambda r: (r.created_at, r.run_id), reverse=True)
        return runs[:limit]

    async def get_run_steps(self, run_id: str):
        steps = [s for (rid, _), s in self._steps.items() if rid == run_id]
        steps.sort(key=lambda s: s.ordinal)
        return steps

    async def list_step_events(self, run_id: str, *, step_id=None, after_seq=0):
        events = [e for e in self._events if e.run_id == run_id]
        if step_id is not None:
            events = [e for e in events if e.step_id == step_id and e.seq > after_seq]
        events.sort(key=lambda e: (e.at, e.step_id, e.seq))
        return events

    # --- Schedules ---

    async def create_schedule(self, schedule: Any) -> None:
        from mash.workflows.store import ScheduleDeduplicatedError

        if schedule.dedup_key is not None:
            for existing in self._schedules.values():
                if (
                    existing.workflow_id == schedule.workflow_id
                    and existing.dedup_key == schedule.dedup_key
                    and existing.status in ("active", "paused")
                ):
                    raise ScheduleDeduplicatedError(existing.schedule_id)
        self._schedules.setdefault(schedule.schedule_id, schedule)

    async def get_schedule(self, schedule_id: str):
        schedule = self._schedules.get(schedule_id)
        return dataclasses.replace(schedule) if schedule is not None else None

    async def list_schedules(self, *, workflow_id=None, origin_session_id=None, status=None, limit=50, offset=0):
        schedules = [
            dataclasses.replace(s) for s in self._schedules.values()
            if (workflow_id is None or s.workflow_id == workflow_id)
            and (origin_session_id is None or s.origin_session_id == origin_session_id)
            and (status is None or s.status == status)
        ]
        schedules.sort(key=lambda s: (s.created_at, s.schedule_id), reverse=True)
        return schedules[offset : offset + limit]

    async def list_due_schedules(self, schedule_id_prefix: str, now: float):
        due = [
            dataclasses.replace(s) for s in self._schedules.values()
            if s.status == "active"
            and s.next_fire_at is not None
            and s.next_fire_at <= now
            and s.schedule_id.startswith(schedule_id_prefix)
        ]
        return sorted(due, key=lambda s: (s.next_fire_at, s.schedule_id))

    async def next_fire_due_at(self, schedule_id_prefix: str):
        due = [
            s.next_fire_at for s in self._schedules.values()
            if s.status == "active"
            and s.next_fire_at is not None
            and s.schedule_id.startswith(schedule_id_prefix)
        ]
        return min(due) if due else None

    async def list_unsettled_schedules(self, schedule_id_prefix: str):
        unsettled = []
        for s in self._schedules.values():
            run = self._runs.get(s.last_run_id or "")
            if (
                s.status in ("active", "paused")
                and s.schedule_id.startswith(schedule_id_prefix)
                and run is not None
                and s.settled_run_id != s.last_run_id
                and run.status in ("completed", "failed", "cancelled")
            ):
                unsettled.append(dataclasses.replace(s))
        return unsettled

    async def fire_schedule(self, schedule_id: str, *, now: float, make_run):
        schedule = self._schedules.get(schedule_id)
        if (
            schedule is None
            or schedule.status != "active"
            or schedule.next_fire_at is None
            or schedule.next_fire_at > now
        ):
            return None
        run = make_run(dataclasses.replace(schedule))
        self._insert_run(run)
        schedule.next_fire_at = None
        schedule.fires += 1
        schedule.last_run_id = run.run_id
        return run

    async def update_schedule(
        self, schedule_id: str, *, statuses, values, unsettled_run_id=None, expected=None
    ):
        schedule = self._schedules.get(schedule_id)
        if schedule is None or schedule.status not in statuses:
            return None
        if any(getattr(schedule, column) != value for column, value in (expected or {}).items()):
            return None
        if unsettled_run_id is not None and (
            schedule.last_run_id != unsettled_run_id
            or schedule.settled_run_id == unsettled_run_id
        ):
            return None
        for column, value in values.items():
            setattr(schedule, column, value)
        return dataclasses.replace(schedule)


@pytest.fixture(autouse=True, scope="session")
def _patch_hosted_runtime_for_tests():
    patcher = pytest.MonkeyPatch()
    # Every in-memory policy store starts with the policy tests submit under,
    # p-1 with the defaults, so a test reaches the host without creating it.
    from mash.policies import Policy
    from mash.policies.models import PolicyRecord
    from mash.policies.store import _InMemoryPolicyStore
    from mash.testing.runtime_fixtures import TEST_POLICY_ID

    seeded_init = _InMemoryPolicyStore.__init__

    def _init_with_test_policy(self) -> None:
        seeded_init(self)
        self.records[TEST_POLICY_ID] = PolicyRecord(
            policy_id=TEST_POLICY_ID, policy=Policy(), created_at=0.0, updated_at=0.0
        )

    patcher.setattr(_InMemoryPolicyStore, "__init__", _init_with_test_policy)
    patcher.setenv("MASH_DATABASE_URL", "postgresql://test/runtime")
    patcher.setattr("mash.runtime.host.host.PostgresRuntimeStore", _TestRuntimeStore)
    patcher.setattr("mash.runtime.host.host.PostgresStore", _TestMemoryStore)
    patcher.setattr("mash.runtime.host.host.WorkflowStore", _TestWorkflowStore)
    patcher.setattr("mash.runtime.server.PostgresRuntimeStore", _TestRuntimeStore)
    # The request loop retries transient step errors with backoff; tests keep
    # the retries and drop the sleeps.
    from mash.runtime import errors as runtime_errors

    async def _retry_without_backoff(fn, **_kwargs):
        return await runtime_errors.retry_transient(fn, base_delay=0.0, max_delay=0.0)

    patcher.setattr("mash.runtime.engine.loop.retry_transient", _retry_without_backoff)
    # Every host a test starts runs its agents on localhost ports in-process unless
    # the test configures a provider itself.
    patcher.setattr(
        "mash.api.app.default_agent_provider",
        lambda host, config: LocalAgentProvider(host),
    )

    # No test reaches a real Docker daemon for sandboxes; a test that wants
    # them configures a LocalSandboxProvider-backed SandboxManager itself.
    async def _no_sandboxes(config):
        del config
        return None

    patcher.setattr("mash.api.app.default_sandboxes", _no_sandboxes)
    original_start = Host.start

    async def _start_with_local_agents(self):
        if self.list_registered_agents() and not self.has_agent_provider():
            self.configure_agent_provider(LocalAgentProvider(self))
        await original_start(self)

    patcher.setattr(Host, "start", _start_with_local_agents)
    yield
    patcher.undo()
