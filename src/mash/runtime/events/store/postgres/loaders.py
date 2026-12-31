"""Data-loaders: all read/write query functions for the Postgres runtime store.

Each function accepts a psycopg AsyncConnectionPool as its first argument.
Row-mapping helpers are co-located here since they are tightly coupled to the
query column lists.
"""

from __future__ import annotations

import json
import time
from typing import Any

from mash.otel import semconv

from ...types import (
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


# ---------------------------------------------------------------------------
# Row mappers
# ---------------------------------------------------------------------------


def dict_to_event(row: dict[str, Any]) -> RuntimeEvent:
    payload = row.get("payload")
    decoded = payload if isinstance(payload, dict) else {}
    request_seq = row.get("request_seq", row.get("seq"))
    return RuntimeEvent(
        event_id=int(row["event_id"]),
        request_id=(
            str(row["request_id"]) if row.get("request_id") is not None else None
        ),
        request_seq=(int(request_seq) if request_seq is not None else None),
        trace_id=row.get("trace_id"),
        agent_id=str(row["agent_id"]),
        session_id=row.get("session_id"),
        host_id=row.get("host_id"),
        workflow_id=row.get("workflow_id"),
        workflow_run_id=row.get("workflow_run_id"),
        event_type=str(row["event_type"]),
        loop_index=(
            int(row["loop_index"]) if row.get("loop_index") is not None else None
        ),
        step_key=row.get("step_key"),
        dedupe_key=row.get("dedupe_key"),
        payload=decoded,
        created_at=float(row["created_at"]),
    )


def dict_to_feedback(row: dict[str, Any]) -> FeedbackRecord:
    context = row.get("context")
    decoded = context if isinstance(context, dict) else {}
    return FeedbackRecord(
        feedback_id=int(row["feedback_id"]),
        feedback_type=str(row["feedback_type"]),
        message=str(row["message"]),
        agent_id=str(row["agent_id"]),
        host_id=row.get("host_id"),
        session_id=row.get("session_id"),
        request_id=row.get("request_id"),
        trace_id=row.get("trace_id"),
        context=decoded,
        created_at=float(row["created_at"]),
    )


def trace_row_to_summary(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "trace_id": str(row["trace_id"]),
        "request_id": str(row["request_id"]) if row.get("request_id") else None,
        "session_id": str(row["session_id"]) if row.get("session_id") else None,
        "host_id": str(row["host_id"]) if row.get("host_id") else None,
        "agent_id": str(row["agent_id"]) if row.get("agent_id") else None,
        "workflow_id": str(row["workflow_id"]) if row.get("workflow_id") else None,
        "workflow_run_id": (
            str(row["workflow_run_id"]) if row.get("workflow_run_id") else None
        ),
        "event_count": int(row["event_count"]),
        "total_tokens": int(row["total_tokens"] or 0),
        "decision_tokens": int(row.get("decision_tokens") or 0),
        "cache_read_tokens": int(row["cache_read_tokens"] or 0),
        "cache_write_tokens": int(row["cache_write_tokens"] or 0),
        "started_at": float(row["started_at"]),
        "latest_event_at": float(row["latest_event_at"]),
        "latest_event_id": int(row["latest_event_id"]),
        "status": str(row["status"]),
    }


def usage_row_to_bucket(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "bucket_start": float(row["bucket_start"]),
        "request_count": int(row["request_count"]),
        "input_tokens": int(row["input_tokens"]),
        "output_tokens": int(row["output_tokens"]),
        "decision_tokens": int(row.get("decision_tokens") or 0),
        "cache_read_tokens": int(row["cache_read_tokens"] or 0),
        "cache_write_tokens": int(row["cache_write_tokens"] or 0),
        "tool_error_count": int(row["tool_error_count"]),
    }


# ---------------------------------------------------------------------------
# Writers
# ---------------------------------------------------------------------------


async def _project_lifecycle(
    cursor: Any,
    event: RuntimeEvent,
    request_seq: int | None,
) -> None:
    """Record the request's lifecycle state alongside the event that caused it.

    Runs in the append transaction, so the state row and the event it reflects
    commit together. The append holds the request's ``runtime_request_seq``
    row lock until it commits, so appends for one request are serialized and
    the last write is the last event; no tiebreak needed here.
    """
    if event.lifecycle is None or not event.request_id:
        return
    status = RequestStatus(event.lifecycle)
    # Only the accepted event says how the request was started; the other
    # lifecycle events leave those columns as the accepted event wrote them.
    start = accepted_request(event)
    await cursor.execute(
        """
        INSERT INTO runtime_request
            (request_id, status, terminal_seq, updated_at, agent_id, app_id,
             policy_id, session_id, started_by, started_at, parent_request_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, COALESCE(%s, 'user'), %s, %s)
        ON CONFLICT (request_id) DO UPDATE
            SET status = EXCLUDED.status,
                terminal_seq = EXCLUDED.terminal_seq,
                updated_at = EXCLUDED.updated_at,
                agent_id = COALESCE(runtime_request.agent_id, EXCLUDED.agent_id),
                app_id = COALESCE(runtime_request.app_id, EXCLUDED.app_id),
                policy_id = COALESCE(runtime_request.policy_id, EXCLUDED.policy_id),
                session_id = COALESCE(runtime_request.session_id, EXCLUDED.session_id),
                started_by = COALESCE(runtime_request.started_by, EXCLUDED.started_by),
                started_at = COALESCE(runtime_request.started_at, EXCLUDED.started_at),
                parent_request_id = COALESCE(
                    runtime_request.parent_request_id, EXCLUDED.parent_request_id
                )
        """,
        (
            event.request_id,
            status.value,
            request_seq if status.terminal else None,
            float(event.created_at),
            event.agent_id,
            accepted_app_id(event),
            accepted_policy_id(event),
            start.session_id if start else None,
            start.started_by if start else None,
            start.started_at if start else None,
            start.parent_request_id if start else None,
        ),
    )


_EVENT_RETURNING = """
    event_id, request_id, seq AS request_seq, trace_id,
    agent_id, session_id, host_id, workflow_id, workflow_run_id,
    event_type, loop_index, step_key, dedupe_key, payload, created_at
"""

# One statement: bump the request's counter and insert the event at that seq.
# The counter's row lock serializes the request's appends until they commit,
# so seq order is commit order. A duplicate dedupe key inserts nothing and
# returns no row; its counter bump leaves a gap in seq.
_APPEND_REQUEST_EVENT = f"""
    WITH next AS (
        INSERT INTO runtime_request_seq AS counter (request_id, last_seq)
        VALUES (%(request_id)s::text, 1)
        ON CONFLICT (request_id) DO UPDATE SET last_seq = counter.last_seq + 1
        RETURNING last_seq
    )
    INSERT INTO runtime_event_log (
        request_id, trace_id, agent_id, session_id, host_id,
        workflow_id, workflow_run_id, seq,
        event_type, loop_index, step_key, dedupe_key, payload, created_at
    )
    SELECT
        %(request_id)s::text, %(trace_id)s::text,
        %(agent_id)s::text, %(session_id)s::text, %(host_id)s::text,
        %(workflow_id)s::text, %(workflow_run_id)s::text, next.last_seq,
        %(event_type)s::text, %(loop_index)s::integer, %(step_key)s::text,
        %(dedupe_key)s::text, %(payload)s::jsonb, %(created_at)s::double precision
    FROM next
    ON CONFLICT (request_id, dedupe_key)
        WHERE request_id IS NOT NULL AND dedupe_key IS NOT NULL
        DO NOTHING
    RETURNING {_EVENT_RETURNING}
"""

_APPEND_EVENT = f"""
    INSERT INTO runtime_event_log (
        request_id, trace_id, agent_id, session_id, host_id,
        workflow_id, workflow_run_id, seq,
        event_type, loop_index, step_key, dedupe_key, payload, created_at
    )
    VALUES (
        NULL, %(trace_id)s, %(agent_id)s, %(session_id)s, %(host_id)s,
        %(workflow_id)s, %(workflow_run_id)s, NULL,
        %(event_type)s, %(loop_index)s, %(step_key)s, %(dedupe_key)s,
        %(payload)s::jsonb, %(created_at)s
    )
    RETURNING {_EVENT_RETURNING}
"""

_SELECT_DEDUPED = f"""
    SELECT {_EVENT_RETURNING}
    FROM runtime_event_log
    WHERE request_id = %s AND dedupe_key = %s
"""


def _event_params(event: RuntimeEvent) -> dict[str, Any]:
    return {
        "request_id": event.request_id,
        "trace_id": event.trace_id,
        "agent_id": event.agent_id,
        "session_id": event.session_id,
        "host_id": event.host_id,
        "workflow_id": event.workflow_id,
        "workflow_run_id": event.workflow_run_id,
        "event_type": event.event_type,
        "loop_index": event.loop_index,
        "step_key": event.step_key,
        "dedupe_key": event.dedupe_key,
        "payload": json.dumps(event.payload or {}, ensure_ascii=True, default=str),
        "created_at": float(event.created_at),
    }


def _projects_state(event: RuntimeEvent) -> bool:
    return (
        event.lifecycle is not None
        or event.event_type == RuntimeEventType.CHAT_END.value
    )


def _chat_usage(event: RuntimeEvent) -> list[int]:
    """Input, output, cache-read, cache-write and decision tokens of a ``chat.end``."""
    if event.event_type != RuntimeEventType.CHAT_END.value:
        return [0, 0, 0, 0, 0]
    attributes = event_attributes(event.payload)
    usage = semconv.token_usage(attributes)
    return [
        usage["input"],
        usage["output"],
        usage["cache_read"],
        usage["cache_write"],
        semconv.decision_tokens(attributes),
    ]


async def _project_rollup(cursor: Any, event: RuntimeEvent, *, inserted: bool) -> None:
    """Fold a lifecycle or ``chat.end`` event into its request's rollup columns.

    Ids keep the first non-null value and ``last_event_at`` only moves
    forward, so projecting a duplicate again changes nothing; tokens are added
    only for an event stored for the first time.
    """
    if event.lifecycle is None and event.event_type != RuntimeEventType.CHAT_END.value:
        return
    usage = _chat_usage(event) if inserted else [0, 0, 0, 0, 0]
    await cursor.execute(
        """
        UPDATE runtime_request
        SET trace_id = COALESCE(trace_id, %s),
            host_id = COALESCE(host_id, %s),
            workflow_id = COALESCE(workflow_id, %s),
            workflow_run_id = COALESCE(workflow_run_id, %s),
            last_event_at = GREATEST(COALESCE(last_event_at, 0), %s),
            input_tokens = input_tokens + %s,
            output_tokens = output_tokens + %s,
            cache_read_tokens = cache_read_tokens + %s,
            cache_write_tokens = cache_write_tokens + %s,
            decision_tokens = decision_tokens + %s
        WHERE request_id = %s
        """,
        (
            event.trace_id,
            event.host_id,
            event.workflow_id,
            event.workflow_run_id,
            float(event.created_at),
            *usage,
            event.request_id,
        ),
    )


async def _insert_request_event(cursor: Any, event: RuntimeEvent) -> tuple[dict[str, Any], bool]:
    """Insert a request's event; the stored row and whether it is new.

    A duplicate dedupe key returns the row stored under it.
    """
    await cursor.execute(_APPEND_REQUEST_EVENT, _event_params(event))
    stored = await cursor.fetchone()
    if stored is not None:
        return stored, True
    await cursor.execute(_SELECT_DEDUPED, (event.request_id, event.dedupe_key))
    existing = await cursor.fetchone()
    if existing is None:
        raise RuntimeError("failed to persist runtime event")
    return existing, False


async def append_event(pool: Any, event: RuntimeEvent) -> RuntimeEvent:
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            if not event.request_id:
                await cursor.execute(_APPEND_EVENT, _event_params(event))
                stored = await cursor.fetchone()
                if stored is None:
                    raise RuntimeError("failed to persist runtime event")
                return dict_to_event(stored)
            if not _projects_state(event):
                # Most events, streamed chunks among them: one autocommit
                # statement, no transaction.
                stored, _ = await _insert_request_event(cursor, event)
                return dict_to_event(stored)
            async with conn.transaction():
                stored, inserted = await _insert_request_event(cursor, event)
                # Project even a duplicate: a deduped terminal event was
                # delivered at the stored row's seq, so the request is terminal
                # there.
                await _project_lifecycle(cursor, event, stored.get("request_seq"))
                await _project_rollup(cursor, event, inserted=inserted)
    return dict_to_event(stored)


async def append_feedback(pool: Any, feedback: FeedbackRecord) -> FeedbackRecord:
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                """
                INSERT INTO runtime_feedback (
                    feedback_type, message, agent_id, host_id, session_id,
                    request_id, trace_id, context, created_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
                RETURNING feedback_id, feedback_type, message, agent_id, host_id,
                          session_id, request_id, trace_id, context, created_at
                """,
                (
                    feedback.feedback_type,
                    feedback.message,
                    feedback.agent_id,
                    feedback.host_id,
                    feedback.session_id,
                    feedback.request_id,
                    feedback.trace_id,
                    json.dumps(feedback.context or {}, ensure_ascii=True, default=str),
                    float(feedback.created_at),
                ),
            )
            stored = await cursor.fetchone()
    if stored is None:
        raise RuntimeError("failed to persist feedback")
    return dict_to_feedback(stored)


# ---------------------------------------------------------------------------
# Readers
# ---------------------------------------------------------------------------


async def list_request_events(
    pool: Any,
    request_id: str,
    *,
    after_seq: int = 0,
) -> list[RuntimeEvent]:
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                """
                SELECT event_id, request_id, seq AS request_seq, trace_id,
                       agent_id, session_id, host_id, event_type, loop_index, step_key,
                       dedupe_key, payload, created_at
                FROM runtime_event_log
                WHERE request_id = %s AND seq > %s
                ORDER BY seq ASC
                """,
                (request_id, int(after_seq)),
            )
            rows = await cursor.fetchall()
    return [dict_to_event(row) for row in rows]


async def list_session_events(
    pool: Any,
    session_id: str,
    *,
    event_types: list[str] | None = None,
) -> list[RuntimeEvent]:
    """Fetch a session's events across *all* agents (companion + routed agents).

    Unlike :func:`list_events`, this is not scoped to one ``agent_id`` — routed
    agents log under their own agent_id but share the session, so metrics aggregation
    needs the whole session in one pass. The bulky ``response`` body is stripped
    from terminal events since only ``response_metadata`` (stop_reason, tokens)
    is needed here.
    """
    clauses = ["session_id = %s"]
    params: list[Any] = [session_id]
    if event_types:
        clauses.append("event_type = ANY(%s)")
        params.append(list(event_types))
    query = f"""
        SELECT event_id, request_id, seq AS request_seq, trace_id,
               agent_id, session_id, host_id, event_type, loop_index, step_key,
               dedupe_key,
               CASE
                   WHEN event_type = 'invoke_agent.end' THEN payload - 'response'
                   ELSE payload
               END AS payload,
               created_at
        FROM runtime_event_log
        WHERE {' AND '.join(clauses)}
        ORDER BY event_id ASC
    """
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(query, tuple(params))
            rows = await cursor.fetchall()
    return [dict_to_event(row) for row in rows]


async def list_events(
    pool: Any,
    agent_id: str,
    *,
    session_id: str | None = None,
    trace_id: str | None = None,
    workflow_run_id: str | None = None,
    event_type_prefix: str | None = None,
    after_event_id: int = 0,
    limit: int | None = None,
) -> list[RuntimeEvent]:
    clauses = ["agent_id = %s", "event_id > %s"]
    params: list[Any] = [agent_id, int(after_event_id)]
    if session_id is not None:
        clauses.append("session_id = %s")
        params.append(session_id)
    if trace_id is not None:
        clauses.append("trace_id = %s")
        params.append(trace_id)
    if workflow_run_id is not None:
        clauses.append("workflow_run_id = %s")
        params.append(workflow_run_id)
    if event_type_prefix is not None:
        clauses.append("event_type LIKE %s")
        params.append(f"{event_type_prefix}%")
    if limit is not None:
        query = f"""
            SELECT event_id, request_id, request_seq, trace_id,
                   agent_id, session_id, host_id, event_type, loop_index, step_key,
                   dedupe_key, payload, created_at
            FROM (
                SELECT event_id, request_id, seq AS request_seq, trace_id,
                       agent_id, session_id, host_id, event_type, loop_index, step_key,
                       dedupe_key, payload, created_at
                FROM runtime_event_log
                WHERE {' AND '.join(clauses)}
                ORDER BY event_id DESC
                LIMIT %s
            ) AS recent_events
            ORDER BY event_id ASC
        """
        params.append(max(1, int(limit)))
    else:
        query = f"""
            SELECT event_id, request_id, seq AS request_seq, trace_id,
                   agent_id, session_id, host_id, event_type, loop_index, step_key,
                   dedupe_key, payload, created_at
            FROM runtime_event_log
            WHERE {' AND '.join(clauses)}
            ORDER BY event_id ASC
        """
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(query, tuple(params))
            rows = await cursor.fetchall()
    return [dict_to_event(row) for row in rows]


async def has_request(pool: Any, request_id: str) -> bool:
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                """
                SELECT 1
                FROM runtime_event_log
                WHERE request_id = %s
                LIMIT 1
                """,
                (request_id,),
            )
            row = await cursor.fetchone()
    return row is not None


async def get_request_id_for_trace(
    pool: Any,
    trace_id: str,
    *,
    agent_id: str | None = None,
) -> str | None:
    """The request a trace belongs to, or None if it has none.

    Trace and request are one-to-one: the trace is minted when the request is
    accepted and ``start_request_trace`` reads it from that row. This resolves
    to the trace's earliest request id, so the answer is deterministic even on
    rows that break that.
    """
    clauses = ["trace_id = %s", "request_id IS NOT NULL"]
    params: list[Any] = [trace_id]
    if agent_id is not None:
        clauses.append("agent_id = %s")
        params.append(agent_id)
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                f"""
                SELECT request_id
                FROM runtime_event_log
                WHERE {' AND '.join(clauses)}
                ORDER BY event_id ASC
                LIMIT 1
                """,
                tuple(params),
            )
            row = await cursor.fetchone()
    return str(row["request_id"]) if row is not None else None


async def list_request_ends(
    pool: Any, *, after_event_id: int = 0, limit: int = 500
) -> list[RuntimeEvent]:
    """Every agent's ``invoke_agent.end`` rows after ``after_event_id``, oldest first."""
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                """
                SELECT event_id, request_id, seq AS request_seq, trace_id,
                       agent_id, session_id, host_id, workflow_id, workflow_run_id,
                       event_type, loop_index, step_key, dedupe_key,
                       payload - 'response' AS payload, created_at
                FROM runtime_event_log
                WHERE event_id > %s AND event_type = 'invoke_agent.end'
                ORDER BY event_id ASC
                LIMIT %s
                """,
                (int(after_event_id), max(1, int(limit))),
            )
            rows = await cursor.fetchall()
    return [dict_to_event(row) for row in rows]


async def get_export_cursor(pool: Any, name: str) -> int | None:
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                "SELECT event_id FROM otel_export_cursor WHERE name = %s", (name,)
            )
            row = await cursor.fetchone()
    return int(row["event_id"]) if row is not None else None


async def latest_event_id(pool: Any) -> int:
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                "SELECT COALESCE(MAX(event_id), 0) AS event_id FROM runtime_event_log"
            )
            row = await cursor.fetchone()
    return int(row["event_id"])


async def set_export_cursor(pool: Any, name: str, event_id: int) -> None:
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                """
                INSERT INTO otel_export_cursor (name, event_id, updated_at)
                VALUES (%s, %s, extract(epoch from now()))
                ON CONFLICT (name) DO UPDATE
                SET event_id = GREATEST(otel_export_cursor.event_id, EXCLUDED.event_id),
                    updated_at = EXCLUDED.updated_at
                """,
                (name, int(event_id)),
            )


async def get_request_identity(pool: Any, request_id: str) -> RequestIdentity | None:
    """The agent, app, policy, session and parent of a request, or None.

    The policy snapshot lives only in the accepted event's request metadata.
    """
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                """
                SELECT r.agent_id, r.app_id, r.policy_id, r.session_id,
                       r.parent_request_id,
                       (
                           SELECT e.payload -> 'request_metadata' -> 'policy'
                           FROM runtime_event_log AS e
                           WHERE e.request_id = r.request_id
                             AND e.event_type = 'invoke_agent.start'
                           ORDER BY e.seq ASC
                           LIMIT 1
                       ) AS policy
                FROM runtime_request AS r WHERE r.request_id = %s
                """,
                (request_id,),
            )
            row = await cursor.fetchone()
    if row is None or row["agent_id"] is None:
        return None
    policy = row["policy"]
    return RequestIdentity(
        agent_id=str(row["agent_id"]),
        app_id=row["app_id"],
        policy_id=row["policy_id"],
        policy=dict(policy) if isinstance(policy, dict) else None,
        session_id=row["session_id"],
        parent_request_id=row["parent_request_id"],
    )


async def get_other_session_policy(
    pool: Any, session_id: str, policy_id: str
) -> str | None:
    """A policy other than ``policy_id`` with a request on the session, or None."""
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                """
                SELECT policy_id
                FROM runtime_request
                WHERE session_id = %s AND policy_id IS NOT NULL AND policy_id <> %s
                LIMIT 1
                """,
                (session_id, policy_id),
            )
            row = await cursor.fetchone()
    return str(row["policy_id"]) if row is not None else None


async def get_request_status(pool: Any, request_id: str) -> RequestStatus | None:
    """The request's recorded lifecycle state, or None if it has none."""
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                "SELECT status FROM runtime_request WHERE request_id = %s",
                (request_id,),
            )
            row = await cursor.fetchone()
    return RequestStatus(str(row["status"])) if row is not None else None




async def list_running_requests(pool: Any, agent_id: str) -> list[str]:
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                """
                SELECT request_id FROM runtime_request
                WHERE agent_id = %s AND status = 'running'
                ORDER BY started_at NULLS LAST, request_id
                """,
                (agent_id,),
            )
            rows = await cursor.fetchall()
    return [str(row["request_id"]) for row in rows]


async def count_recovery(pool: Any, request_id: str) -> int:
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                """
                UPDATE runtime_request SET recoveries = recoveries + 1
                WHERE request_id = %s
                RETURNING recoveries
                """,
                (request_id,),
            )
            row = await cursor.fetchone()
    return int(row["recoveries"]) if row is not None else 0


async def read_request_stream(
    pool: Any,
    request_id: str,
    *,
    after_seq: int = 0,
) -> tuple[list[RuntimeEvent], bool]:
    """Read a request's events and its terminality as one consistent pair.

    Reading the two separately let an append land between them and yield a
    mutually inconsistent result: events truncated before the terminal row,
    ``terminal`` already true. Consumers read that as "the terminal event was
    delivered" and stop, so the stream closed without ever emitting it.

    Terminality is therefore reported only over the prefix this call returns.
    The lifecycle scan is bounded by the highest seq the event read saw, so an
    event appended between the two queries has a higher seq and cannot flip
    ``terminal`` for a row the caller was not given. When there are no new
    events the bound is the caller's cursor, so a terminal event that lands
    mid-call is reported on the next read, together with its event.
    """
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                """
                SELECT event_id, request_id, seq AS request_seq, trace_id,
                       agent_id, session_id, host_id, event_type, loop_index, step_key,
                       dedupe_key, payload, created_at
                FROM runtime_event_log
                WHERE request_id = %s AND seq > %s
                ORDER BY seq ASC
                """,
                (request_id, int(after_seq)),
            )
            rows = await cursor.fetchall()
            events = [dict_to_event(row) for row in rows]
            bound = (
                int(events[-1].request_seq or 0) if events else int(after_seq)
            )
            await cursor.execute(
                """
                SELECT terminal_seq
                FROM runtime_request
                WHERE request_id = %s AND terminal_seq IS NOT NULL
                  AND terminal_seq <= %s
                """,
                (request_id, bound),
            )
            terminal = await cursor.fetchone() is not None
    return events, terminal


async def is_request_terminal(pool: Any, request_id: str) -> bool:
    """Whether the request has reached a terminal state."""
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                "SELECT terminal_seq FROM runtime_request WHERE request_id = %s",
                (request_id,),
            )
            row = await cursor.fetchone()
    return row is not None and row["terminal_seq"] is not None


def request_row_to_record(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "request_id": str(row["request_id"]),
        "agent_id": str(row["agent_id"]) if row.get("agent_id") else None,
        "app_id": str(row["app_id"]) if row.get("app_id") else None,
        "policy_id": str(row["policy_id"]) if row.get("policy_id") else None,
        "session_id": str(row["session_id"]) if row.get("session_id") else None,
        "message": str(row["message"]) if row.get("message") is not None else "",
        "status": str(row["status"]),
        "started_by": str(row["started_by"]),
        "parent_request_id": (
            str(row["parent_request_id"]) if row.get("parent_request_id") else None
        ),
        "started_at": (
            float(row["started_at"]) if row.get("started_at") is not None else None
        ),
    }


_REQUEST_RECORD_SELECT = """
    SELECT r.request_id, r.agent_id, r.app_id, r.policy_id, r.session_id, r.status,
           r.started_by, r.parent_request_id, r.started_at,
           (
               SELECT e.payload ->> 'message'
               FROM runtime_event_log AS e
               WHERE e.request_id = r.request_id
                 AND e.event_type = 'invoke_agent.start'
               ORDER BY e.seq ASC
               LIMIT 1
           ) AS message
    FROM runtime_request AS r
"""


async def list_session_requests(
    pool: Any,
    session_id: str,
    *,
    status: str | None = None,
    started_by: str | None = None,
) -> list[dict[str, Any]]:
    """A session's requests, newest first, optionally filtered."""
    clauses = ["r.session_id = %s"]
    params: list[Any] = [session_id]
    for column, value in (
        ("status", status),
        ("started_by", started_by),
    ):
        if value is not None:
            clauses.append(f"r.{column} = %s")
            params.append(value)
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                f"""
                {_REQUEST_RECORD_SELECT}
                WHERE {' AND '.join(clauses)}
                ORDER BY r.started_at DESC NULLS LAST, r.request_id ASC
                """,
                tuple(params),
            )
            rows = await cursor.fetchall()
    return [request_row_to_record(row) for row in rows]


async def list_child_requests(
    pool: Any,
    parent_request_id: str,
    *,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """The requests a request started (the companion's routed request), oldest first."""
    clauses = ["r.parent_request_id = %s"]
    params: list[Any] = [parent_request_id]
    if status is not None:
        clauses.append("r.status = %s")
        params.append(status)
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                f"""
                {_REQUEST_RECORD_SELECT}
                WHERE {' AND '.join(clauses)}
                ORDER BY r.started_at ASC NULLS LAST, r.request_id ASC
                """,
                tuple(params),
            )
            rows = await cursor.fetchall()
    return [request_row_to_record(row) for row in rows]


async def list_feedback(
    pool: Any,
    agent_id: str,
    *,
    after: float,
    before: float | None = None,
    feedback_type: str | None = None,
    session_id: str | None = None,
    q: str | None = None,
    limit: int | None = None,
) -> list[FeedbackRecord]:
    clauses = ["agent_id = %s", "created_at > %s"]
    params: list[Any] = [agent_id, float(after)]
    if before is not None:
        clauses.append("created_at < %s")
        params.append(float(before))
    if feedback_type is not None:
        clauses.append("feedback_type = %s")
        params.append(feedback_type)
    if session_id is not None:
        clauses.append("session_id = %s")
        params.append(session_id)

    query_term = (q or "").strip()
    if query_term:
        clauses.append(
            "to_tsvector('simple', COALESCE(message, '')) "
            "@@ plainto_tsquery('simple', %s)"
        )
        params.append(query_term)
        order_by = (
            "ts_rank_cd(to_tsvector('simple', COALESCE(message, '')), "
            "plainto_tsquery('simple', %s)) DESC, created_at DESC, feedback_id DESC"
        )
        params.append(query_term)
    else:
        order_by = "created_at DESC, feedback_id DESC"

    query = f"""
        SELECT feedback_id, feedback_type, message, agent_id, host_id,
               session_id, request_id, trace_id, context, created_at
        FROM runtime_feedback
        WHERE {' AND '.join(clauses)}
        ORDER BY {order_by}
    """
    if limit is not None:
        query += "\nLIMIT %s"
        params.append(max(1, int(limit)))

    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(query, tuple(params))
            rows = await cursor.fetchall()
    return [dict_to_feedback(row) for row in rows]


# The API's trace statuses, by request status.
_TRACE_STATUS_SQL = """
    CASE status
        WHEN 'failed' THEN 'error'
        WHEN 'running' THEN 'in_progress'
        ELSE status
    END
"""
_REQUEST_STATUS_BY_TRACE_STATUS = {
    "completed": "completed",
    "error": "failed",
    "cancelled": "cancelled",
    "in_progress": "running",
}


async def list_recent_traces(
    pool: Any,
    agent_id: str | None = None,
    *,
    session_id: str | None = None,
    status: str | None = None,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """The most recently active traces, newest first; one per request.

    The page comes from ``runtime_request`` by ``last_event_at``; the event
    log is read only for the requests on it. ``agent_id=None`` lists a
    session's traces across every agent (companion, routed agents, workflow steps).
    """
    filters = ["trace_id IS NOT NULL"]
    params: list[Any] = []
    if agent_id is not None:
        filters.append("agent_id = %s")
        params.append(agent_id)
    if session_id is not None:
        filters.append("session_id = %s")
        params.append(session_id)
    if status is not None:
        request_status = _REQUEST_STATUS_BY_TRACE_STATUS.get(status)
        if request_status is None:
            return []
        filters.append("status = %s")
        params.append(request_status)
    params.append(max(1, int(limit)))
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                f"""
                WITH page AS (
                    SELECT request_id, trace_id, session_id, host_id, agent_id,
                           workflow_id, workflow_run_id, last_event_at,
                           {_TRACE_STATUS_SQL} AS status,
                           input_tokens + output_tokens AS total_tokens,
                           decision_tokens, cache_read_tokens, cache_write_tokens
                    FROM runtime_request
                    WHERE {' AND '.join(filters)}
                    ORDER BY last_event_at DESC, request_id DESC
                    LIMIT %s
                )
                SELECT page.*,
                       events.event_count,
                       COALESCE(events.started_at, page.last_event_at) AS started_at,
                       COALESCE(events.latest_event_at, page.last_event_at) AS latest_event_at,
                       COALESCE(events.latest_event_id, 0) AS latest_event_id
                FROM page
                CROSS JOIN LATERAL (
                    SELECT COUNT(*) AS event_count,
                           MIN(created_at) AS started_at,
                           MAX(created_at) AS latest_event_at,
                           MAX(event_id) AS latest_event_id
                    FROM runtime_event_log
                    WHERE runtime_event_log.request_id = page.request_id
                ) AS events
                ORDER BY page.last_event_at DESC, page.request_id DESC
                """,
                tuple(params),
            )
            rows = await cursor.fetchall()
    return [trace_row_to_summary(row) for row in rows]


async def list_recent_messages(
    pool: Any, session_id: str, *, limit: int = 5
) -> list[dict[str, Any]]:
    """The session's latest messages, newest first, each with every request it
    took, in order (``group_messages``).

    A message is a request with no parent: the companion's first, whose loop's
    other requests are its children. Its status is its event's when it has one.
    """
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                f"""
                WITH roots AS (
                    SELECT request_id, started_at FROM runtime_request
                    WHERE session_id = %s AND parent_request_id IS NULL
                      AND trace_id IS NOT NULL
                    ORDER BY started_at DESC NULLS LAST, request_id DESC
                    LIMIT %s
                )
                SELECT roots.request_id AS root_request_id,
                       (
                           SELECT e.status FROM events AS e
                           WHERE e.request_id = roots.request_id LIMIT 1
                       ) AS event_status,
                       r.request_id, r.agent_id, r.trace_id, r.started_at,
                       {_TRACE_STATUS_SQL} AS status,
                       log.*
                FROM roots
                JOIN runtime_request AS r
                  ON r.request_id = roots.request_id OR r.parent_request_id = roots.request_id
                CROSS JOIN LATERAL (
                    SELECT MAX(payload ->> 'message') FILTER (WHERE event_type = %s) AS message,
                           MAX(created_at) FILTER (WHERE event_type = %s) AS ended_at,
                           MAX(created_at) AS latest_event_at,
                           COUNT(*) FILTER (WHERE event_type = %s) AS step_count,
                           COUNT(*) FILTER (WHERE event_type = %s) AS tool_call_count,
                           COUNT(*) FILTER (
                               WHERE event_type = %s AND payload ->> 'status' = 'error'
                           ) AS tool_error_count,
                           COALESCE(SUM(GREATEST(call.context - call.output, call.input)), 0)
                               AS input_tokens,
                           COALESCE(SUM(call.output), 0) AS output_tokens,
                           COALESCE(SUM(call.cache_read), 0) AS cache_read_tokens,
                           COALESCE(SUM(call.cache_write), 0) AS cache_write_tokens
                    FROM runtime_event_log
                    -- Some providers leave cached input out of a call's input
                    -- tokens. Its context size counts it for all of them.
                    LEFT JOIN LATERAL (
                        SELECT COALESCE((payload ->> 'context_tokens')::bigint, 0) AS context,
                               COALESCE((usage ->> 'gen_ai.usage.input_tokens')::bigint, 0)
                                   AS input,
                               COALESCE((usage ->> 'gen_ai.usage.output_tokens')::bigint, 0)
                                   AS output,
                               (usage ->> 'gen_ai.usage.cache_read.input_tokens')::bigint
                                   AS cache_read,
                               (usage ->> 'gen_ai.usage.cache_creation.input_tokens')::bigint
                                   AS cache_write
                        FROM (SELECT payload -> 'attributes' AS usage) AS attributes
                    ) AS call ON event_type = %s
                    WHERE runtime_event_log.request_id = r.request_id
                ) AS log
                ORDER BY roots.started_at DESC NULLS LAST, roots.request_id DESC,
                         r.started_at, r.request_id
                """,
                (
                    session_id,
                    max(1, int(limit)),
                    RuntimeEventType.INVOKE_AGENT_START.value,
                    RuntimeEventType.INVOKE_AGENT_END.value,
                    RuntimeEventType.STEP_END.value,
                    RuntimeEventType.EXECUTE_TOOL_END.value,
                    RuntimeEventType.EXECUTE_TOOL_END.value,
                    RuntimeEventType.CHAT_END.value,
                ),
            )
            rows = await cursor.fetchall()
    return group_messages(rows)


_TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
_MESSAGE_STATUS_BY_EVENT_STATUS = {
    "started": "in_progress",
    "completed": "completed",
    "failed": "error",
    "cancelled": "cancelled",
}


def group_messages(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One record per message from one row per request, both in the rows' order.

    ``input_tokens`` counts cached input, whichever the provider. A request
    still running lasts until its latest event. A message lasts from its first
    request's start to its last one's end, the time between requests included.
    """
    messages: dict[str, dict[str, Any]] = {}
    for row in rows:
        root = str(row["root_request_id"])
        started_at = float(row["started_at"] or 0.0)
        ended_at = float(row["ended_at"] or row["latest_event_at"] or started_at)
        message = messages.setdefault(
            root,
            {
                "request_id": root,
                "message": "",
                "status": "completed",
                "started_at": started_at,
                "duration_ms": 0.0,
                "tokens": dict.fromkeys(_TOKEN_KEYS, 0),
                "requests": [],
            },
        )
        if str(row["request_id"]) == root:
            message["message"] = str(row["message"] or "")
        tokens = {key: int(row[key] or 0) for key in _TOKEN_KEYS}
        for key, value in tokens.items():
            message["tokens"][key] += value
        message["duration_ms"] = max(
            message["duration_ms"], round((ended_at - message["started_at"]) * 1000.0, 3)
        )
        # The last request's, unless the event says how the message ended.
        message["status"] = _MESSAGE_STATUS_BY_EVENT_STATUS.get(
            str(row["event_status"]), str(row["status"])
        )
        message["requests"].append(
            {
                "request_id": str(row["request_id"]),
                "agent_id": str(row["agent_id"] or ""),
                "trace_id": str(row["trace_id"] or ""),
                "status": str(row["status"]),
                "started_at": started_at,
                "duration_ms": round(max(0.0, ended_at - started_at) * 1000.0, 3),
                "step_count": int(row["step_count"] or 0),
                "tool_call_count": int(row["tool_call_count"] or 0),
                "tool_error_count": int(row["tool_error_count"] or 0),
                "tokens": tokens,
            }
        )
    return list(messages.values())


async def list_thought_traces(
    pool: Any, agent_id: str | None = None, *, limit: int = 50, trace_id: str | None = None,
) -> list[dict[str, Any]]:
    """Newest thought-bearing traces, with all their original summaries.

    Filter empty/non-string summaries before limiting *traces*, never events.
    One statement gives the selected traces and their contents one snapshot.
    agent_id scopes both selection and returned events, including shared traces.
    """
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute("""
                WITH recent AS (
                    SELECT agent_id, trace_id, MAX(created_at) AS latest_thought_at,
                           MAX(event_id) AS latest_event_id
                    FROM runtime_event_log
                    WHERE trace_id IS NOT NULL
                      AND event_type = 'chat.end'
                      AND jsonb_typeof(payload -> 'thought_summary') = 'string'
                      AND payload ->> 'thought_summary' ~ '[^[:space:]]'
                      AND (%s::text IS NULL OR agent_id = %s)
                      AND (%s::text IS NULL OR trace_id = %s)
                    GROUP BY agent_id, trace_id
                    ORDER BY latest_thought_at DESC, latest_event_id DESC
                    LIMIT %s
                )
                SELECT t.event_id, t.agent_id, t.trace_id, t.session_id,
                       t.request_id, t.created_at, t.payload ->> 'thought_summary' AS thought_summary,
                       r.latest_thought_at
                FROM recent r JOIN runtime_event_log t USING (agent_id, trace_id)
                WHERE t.event_type = 'chat.end'
                  AND jsonb_typeof(t.payload -> 'thought_summary') = 'string'
                  AND t.payload ->> 'thought_summary' ~ '[^[:space:]]'
                ORDER BY r.latest_thought_at DESC, r.latest_event_id DESC,
                         t.created_at, t.event_id
            """, (agent_id, agent_id, trace_id, trace_id, max(1, min(limit, 50))))
            rows = await cursor.fetchall()
    traces: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        key = (row['agent_id'], row['trace_id'])
        trace = traces.setdefault(key, {
            'trace_id': row['trace_id'], 'agent_id': row['agent_id'],
            'session_id': row['session_id'], 'latest_thought_at': row['latest_thought_at'],
            'summaries': [],
        })
        trace['summaries'].append({
            'event_id': row['event_id'], 'request_id': row['request_id'],
            'created_at': row['created_at'], 'thought_summary': row['thought_summary'],
        })
    return list(traces.values())


async def list_sessions(
    pool: Any,
    *,
    agent_id: str | None = None,
    workflow_id: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Sessions by latest activity, rolled up from their requests.

    ``agent_id`` matches sessions the agent ran any request in; ``workflow_id`` matches sessions where that workflow ran. The
    owner is the agent of the session's first request.
    """
    filters = ["TRUE"]
    params: list[Any] = []
    if agent_id is not None:
        filters.append("%s = ANY(sessions.agent_ids)")
        params.append(agent_id)
    if workflow_id is not None:
        filters.append("%s = ANY(sessions.workflow_ids)")
        params.append(workflow_id)
    sql = f"""
        SELECT *, COUNT(*) OVER () AS total_count FROM (
            SELECT
                session_id,
                (ARRAY_AGG(agent_id ORDER BY COALESCE(started_at, updated_at), request_id))[1]
                    AS owner_agent_id,
                ARRAY_AGG(DISTINCT agent_id) FILTER (WHERE agent_id IS NOT NULL)
                    AS agent_ids,
                ARRAY_AGG(DISTINCT workflow_id) FILTER (WHERE workflow_id IS NOT NULL)
                    AS workflow_ids,
                MAX(host_id) AS host_id,
                MIN(COALESCE(started_at, updated_at)) AS started_at,
                COALESCE(MAX(last_event_at), MAX(updated_at)) AS latest_event_at,
                COUNT(trace_id) AS trace_count,
                SUM(input_tokens + output_tokens) AS total_tokens,
                SUM(decision_tokens) AS decision_tokens,
                SUM(cache_read_tokens) AS cache_read_tokens,
                SUM(cache_write_tokens) AS cache_write_tokens
            FROM runtime_request
            WHERE session_id IS NOT NULL
            GROUP BY session_id
        ) sessions
        WHERE {' AND '.join(filters)}
        ORDER BY sessions.latest_event_at DESC, sessions.session_id ASC
    """
    if limit is not None:
        sql += "\n        LIMIT %s"
        params.append(max(1, int(limit)))
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(sql, tuple(params))
            rows = await cursor.fetchall()
    sessions = [
        {
            "session_id": str(row["session_id"]),
            "owner_agent_id": (
                str(row["owner_agent_id"]) if row.get("owner_agent_id") else None
            ),
            "agent_ids": [str(a) for a in (row.get("agent_ids") or [])],
            "workflow_ids": [str(w) for w in (row.get("workflow_ids") or [])],
            "host_id": str(row["host_id"]) if row.get("host_id") else None,
            "started_at": float(row["started_at"]),
            "latest_event_at": float(row["latest_event_at"]),
            "trace_count": int(row["trace_count"] or 0),
            "total_tokens": int(row["total_tokens"] or 0),
            "decision_tokens": int(row["decision_tokens"] or 0),
            "cache_read_tokens": int(row["cache_read_tokens"] or 0),
            "cache_write_tokens": int(row["cache_write_tokens"] or 0),
        }
        for row in rows
    ]
    total = int(rows[0]["total_count"]) if rows else 0
    return {"sessions": sessions, "total": total}


# A session's requests and every request they started, at any depth: the
# companion's children run in sessions of their own.
_SESSION_TREE = """
    WITH RECURSIVE tree(request_id, agent_id, parent_request_id) AS (
        SELECT request_id, agent_id, parent_request_id
        FROM runtime_request
        WHERE session_id = %s
        UNION
        SELECT child.request_id, child.agent_id, child.parent_request_id
        FROM runtime_request AS child
        JOIN tree ON child.parent_request_id = tree.request_id
    )
"""


async def session_usage(pool: Any, session_id: str) -> dict[str, Any]:
    """Tokens a session used, its routed requests included, by agent."""
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                _SESSION_TREE
                + """
                SELECT tree.agent_id,
                       COUNT(*) FILTER (WHERE tree.parent_request_id IS NULL)
                           AS request_count,
                       COUNT(*) FILTER (WHERE tree.parent_request_id IS NOT NULL)
                           AS routed_count,
                       COALESCE(SUM(r.input_tokens), 0) AS input_tokens,
                       COALESCE(SUM(r.output_tokens), 0) AS output_tokens,
                       COALESCE(SUM(r.cache_read_tokens), 0) AS cache_read_tokens,
                       COALESCE(SUM(r.cache_write_tokens), 0) AS cache_write_tokens,
                       COALESCE(SUM(r.decision_tokens), 0) AS decision_tokens
                FROM tree
                JOIN runtime_request AS r ON r.request_id = tree.request_id
                GROUP BY tree.agent_id
                """,
                (session_id,),
            )
            rows = await cursor.fetchall()
            await cursor.execute(
                _SESSION_TREE
                + """
                SELECT DISTINCT tree.agent_id,
                       e.payload -> 'attributes' ->> 'gen_ai.request.model' AS model
                FROM tree
                JOIN runtime_event_log AS e
                  ON e.request_id = tree.request_id AND e.event_type = %s
                """,
                (session_id, RuntimeEventType.CHAT_END.value),
            )
            model_rows = await cursor.fetchall()
    models: dict[str, list[str]] = {}
    for row in model_rows:
        if row["model"]:
            models.setdefault(str(row["agent_id"] or ""), []).append(str(row["model"]))
    agents = [
        {
            "agent_id": str(row["agent_id"] or ""),
            "models": sorted(models.get(str(row["agent_id"] or ""), [])),
            "request_count": int(row["request_count"]),
            "routed_count": int(row["routed_count"]),
            "input_tokens": int(row["input_tokens"]),
            "output_tokens": int(row["output_tokens"]),
            "cache_read_tokens": int(row["cache_read_tokens"]),
            "cache_write_tokens": int(row["cache_write_tokens"]),
            "decision_tokens": int(row["decision_tokens"]),
        }
        for row in rows
    ]
    return usage_totals(agents)


async def aggregate_usage(
    pool: Any,
    agent_id: str,
    *,
    session_id: str | None = None,
    bucket: str = "day",
    from_ts: float | None = None,
    to_ts: float | None = None,
) -> list[dict[str, Any]]:
    bucket_seconds = 3600 if str(bucket).lower() == "hour" else 86400
    # Placeholders are bound in SQL text order: the two bucket divisors and
    # the tool-end event type live in the SELECT, ahead of the WHERE-clause
    # filters.
    filters = ["agent_id = %s"]
    params: list[Any] = [
        bucket_seconds,
        bucket_seconds,
        RuntimeEventType.EXECUTE_TOOL_END.value,
        agent_id,
    ]
    if session_id is not None:
        filters.append("session_id = %s")
        params.append(session_id)
    if from_ts is not None:
        filters.append("created_at >= %s")
        params.append(float(from_ts))
    if to_ts is not None:
        filters.append("created_at < %s")
        params.append(float(to_ts))
    query = f"""
        SELECT
            floor(created_at / %s) * %s AS bucket_start,
            COUNT(DISTINCT trace_id) AS request_count,
            COALESCE(SUM(
                CASE WHEN event_type = 'chat.end' THEN
                    COALESCE(NULLIF(payload -> 'attributes' ->> 'gen_ai.usage.input_tokens', '')::numeric, 0)
                ELSE 0 END
            ), 0) AS input_tokens,
            COALESCE(SUM(
                CASE WHEN event_type = 'chat.end' THEN
                    COALESCE(NULLIF(payload -> 'attributes' ->> 'gen_ai.usage.output_tokens', '')::numeric, 0)
                ELSE 0 END
            ), 0) AS output_tokens,
            COALESCE(SUM(
                CASE WHEN event_type = 'chat.end' THEN
                    COALESCE(NULLIF(payload -> 'attributes' ->> 'gen_ai.usage.cache_read.input_tokens', '')::numeric, 0)
                ELSE 0 END
            ), 0) AS cache_read_tokens,
            COALESCE(SUM(
                CASE WHEN event_type = 'chat.end' THEN
                    COALESCE(NULLIF(payload -> 'attributes' ->> 'gen_ai.usage.cache_creation.input_tokens', '')::numeric, 0)
                ELSE 0 END
            ), 0) AS cache_write_tokens,
            COALESCE(SUM(
                CASE WHEN event_type = 'chat.end'
                      AND payload -> 'attributes' ->> 'mash.model.kind' = 'decision' THEN
                    COALESCE(NULLIF(payload -> 'attributes' ->> 'gen_ai.usage.input_tokens', '')::numeric, 0)
                ELSE 0 END
            ), 0) AS decision_tokens,
            COALESCE(SUM(
                CASE
                    WHEN event_type = %s
                     AND (payload ->> 'status') = 'error'
                    THEN 1 ELSE 0
                END
            ), 0) AS tool_error_count
        FROM runtime_event_log
        WHERE {' AND '.join(filters)}
        GROUP BY bucket_start
        ORDER BY bucket_start ASC
    """
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(query, tuple(params))
            rows = await cursor.fetchall()
    return [usage_row_to_bucket(row) for row in rows]


async def count_tool_invocations(
    pool: Any,
    agent_id: str,
    *,
    from_ts: float | None = None,
    to_ts: float | None = None,
) -> list[dict[str, Any]]:
    filters = [
        "agent_id = %s",
        f"event_type = '{RuntimeEventType.EXECUTE_TOOL_END.value}'",
        "payload->'attributes'->>'gen_ai.tool.name' IS NOT NULL",
    ]
    params: list[Any] = [agent_id]
    if from_ts is not None:
        filters.append("created_at >= %s")
        params.append(float(from_ts))
    if to_ts is not None:
        filters.append("created_at < %s")
        params.append(float(to_ts))
    query = f"""
        SELECT payload->'attributes'->>'gen_ai.tool.name' AS tool_name, COUNT(*) AS count
        FROM runtime_event_log
        WHERE {' AND '.join(filters)}
        GROUP BY payload->'attributes'->>'gen_ai.tool.name'
        ORDER BY count DESC
    """
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(query, tuple(params))
            rows = await cursor.fetchall()
    return [{"tool_name": str(row["tool_name"]), "count": int(row["count"])} for row in rows]


async def count_skill_invocations(
    pool: Any,
    agent_id: str,
    *,
    from_ts: float | None = None,
    to_ts: float | None = None,
) -> list[dict[str, Any]]:
    filters = [
        "agent_id = %s",
        f"event_type = '{RuntimeEventType.EXECUTE_TOOL_END.value}'",
        "payload->'attributes'->>'gen_ai.tool.name' = 'Skill'",
        "payload->'result'->'metadata'->>'skill_name' IS NOT NULL",
    ]
    params: list[Any] = [agent_id]
    if from_ts is not None:
        filters.append("created_at >= %s")
        params.append(float(from_ts))
    if to_ts is not None:
        filters.append("created_at < %s")
        params.append(float(to_ts))
    query = f"""
        SELECT payload->'result'->'metadata'->>'skill_name' AS skill_name,
               COUNT(*) AS count
        FROM runtime_event_log
        WHERE {' AND '.join(filters)}
        GROUP BY skill_name
        ORDER BY count DESC
    """
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(query, tuple(params))
            rows = await cursor.fetchall()
    return [{"skill_name": str(row["skill_name"]), "count": int(row["count"])} for row in rows]
