"""Postgres-backed store for workflow runs, steps, the step audit log, and
schedules.

These tables are a run's durable state: the engine resumes a run from its
completed ``workflow_steps`` rows. The connection-taking functions
(``insert_run``, ``upsert_step``, ``append_step_event`` …) each take an open
connection; ``WorkflowStore`` wraps them over the process's shared pool.

Timestamps are epoch seconds, matching the rest of the Mash schema.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any, Callable

from mash.storage.pool import acquire_pool, release_pool


# Run statuses. A run is queued, then running, then ended.
RUN_QUEUED = "queued"
RUN_RUNNING = "running"
RUN_COMPLETED = "completed"
RUN_FAILED = "failed"
RUN_CANCELLED = "cancelled"
RUN_TERMINAL = frozenset({RUN_COMPLETED, RUN_FAILED, RUN_CANCELLED})
RUN_ACTIVE = frozenset({RUN_QUEUED, RUN_RUNNING})

# Schedule statuses. An active schedule fires at its cron times; a paused one
# fires nothing until it is resumed; an ended one never fires again.
SCHEDULE_ACTIVE = "active"
SCHEDULE_PAUSED = "paused"
SCHEDULE_ENDED = "ended"
SCHEDULE_OPEN = frozenset({SCHEDULE_ACTIVE, SCHEDULE_PAUSED})

# Why a schedule ended.
END_DONE = "done"
END_UNTIL = "until"
END_CANCELLED = "cancelled"
END_FAILED = "failed"

# Step statuses.
STEP_PENDING = "pending"
STEP_RUNNING = "running"
STEP_COMPLETED = "completed"
STEP_FAILED = "failed"

# Step audit event types.
STEP_EVENT_STARTED = "step.started"
STEP_EVENT_COMPLETED = "step.completed"
STEP_EVENT_FAILED = "step.failed"
STEP_EVENT_RETRIED = "step.retried"


@dataclass
class WorkflowRunRecord:
    run_id: str
    workflow_id: str
    status: str
    workflow_input: dict[str, Any] = field(default_factory=dict)
    # The WorkflowDefinition the run executes, as JSON.
    definition: dict[str, Any] = field(default_factory=dict)
    # The schedule that fired the run; None for a one-off run.
    schedule_id: str | None = None
    # The previous run's last output, merged into the first step's input.
    carry: dict[str, Any] | None = None
    # Attempts a step gets before the run fails.
    max_attempts: int = 1
    # The last step's output.
    result: dict[str, Any] | None = None
    error: str | None = None
    dedup_key: str | None = None
    # The session that started the run; its exit event is posted there.
    origin_session_id: str | None = None
    app_id: str | None = None
    policy_id: str | None = None
    # The policy the run took at start, kept on resume.
    policy: dict[str, Any] | None = None
    created_at: float = 0.0
    started_at: float | None = None
    finished_at: float | None = None


@dataclass
class WorkflowScheduleRecord:
    schedule_id: str
    workflow_id: str
    cron: str
    status: str
    # The WorkflowDefinition each run copies, as JSON.
    definition: dict[str, Any] = field(default_factory=dict)
    workflow_input: dict[str, Any] = field(default_factory=dict)
    max_attempts: int = 1
    # Epoch seconds after which the schedule fires no more; None runs on.
    until: float | None = None
    end_reason: str | None = None
    # When the next run is due; None while a run is in flight or not active.
    next_fire_at: float | None = None
    fires: int = 0
    # Failed runs in a row.
    failures: int = 0
    last_run_id: str | None = None
    # The last run whose end the schedule took in.
    settled_run_id: str | None = None
    # The last completed run's last output; the next run starts from it.
    last_output: dict[str, Any] | None = None
    origin_session_id: str | None = None
    app_id: str | None = None
    policy_id: str | None = None
    dedup_key: str | None = None
    created_at: float = 0.0
    ended_at: float | None = None


@dataclass
class WorkflowStepRecord:
    run_id: str
    workflow_id: str
    step_id: str
    ordinal: int
    kind: str
    status: str
    input_snapshot: dict[str, Any] | None = None
    output_snapshot: dict[str, Any] | None = None
    error: str | None = None
    attempt: int = 1
    agent_request_id: str | None = None
    started_at: float | None = None
    finished_at: float | None = None


@dataclass
class WorkflowStepEventRecord:
    run_id: str
    workflow_id: str
    step_id: str
    attempt: int
    event_type: str
    seq: int
    at: float
    payload: dict[str, Any] = field(default_factory=dict)


def _json(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=True, default=str)


# --- Connection-taking write functions (the atomic path) ---------------------


class RunDeduplicatedError(RuntimeError):
    """An active run already has the workflow's dedup key."""

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        super().__init__(f"workflow run '{run_id}' is already active for this dedup key")


async def insert_run(conn: Any, run: WorkflowRunRecord) -> None:
    """Insert the run, or raise ``RunDeduplicatedError`` for an active dedup key."""
    async with conn.cursor() as cursor:
        await cursor.execute(
            """
            INSERT INTO workflow_runs (
                run_id, workflow_id, status, workflow_input, definition,
                schedule_id, carry, max_attempts, result, error, dedup_key,
                origin_session_id, app_id, policy_id, policy, created_at,
                started_at, finished_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                      %s, %s, %s)
            ON CONFLICT DO NOTHING
            RETURNING run_id
            """,
            (
                run.run_id,
                run.workflow_id,
                run.status,
                _json(run.workflow_input or {}),
                _json(run.definition or {}),
                run.schedule_id,
                _json(run.carry),
                run.max_attempts,
                _json(run.result),
                run.error,
                run.dedup_key,
                run.origin_session_id,
                run.app_id,
                run.policy_id,
                _json(run.policy),
                run.created_at,
                run.started_at,
                run.finished_at,
            ),
        )
        if await cursor.fetchone() is not None or run.dedup_key is None:
            return
        await cursor.execute(
            """
            SELECT run_id FROM workflow_runs
            WHERE workflow_id = %s AND dedup_key = %s
              AND status IN ('queued', 'running')
            """,
            (run.workflow_id, run.dedup_key),
        )
        row = await cursor.fetchone()
        if row is not None:
            raise RunDeduplicatedError(str(row["run_id"]))


async def mark_run_started(conn: Any, run_id: str, started_at: float) -> bool:
    """Mark an active run running; False when it already ended (say, cancelled)."""
    async with conn.cursor() as cursor:
        await cursor.execute(
            """
            UPDATE workflow_runs
            SET status = %s, started_at = COALESCE(started_at, %s)
            WHERE run_id = %s AND status IN ('queued', 'running')
            RETURNING run_id
            """,
            (RUN_RUNNING, started_at, run_id),
        )
        return await cursor.fetchone() is not None


async def finish_run(
    conn: Any,
    run_id: str,
    *,
    status: str,
    result: dict[str, Any] | None,
    error: str | None,
    finished_at: float,
) -> bool:
    """End the run with a terminal status; False when it had already ended."""
    async with conn.cursor() as cursor:
        await cursor.execute(
            """
            UPDATE workflow_runs
            SET status = %s, result = COALESCE(%s, result),
                error = %s, finished_at = %s,
                finished_seq = nextval('workflow_run_finished_seq')
            WHERE run_id = %s AND status IN ('queued', 'running')
            RETURNING run_id
            """,
            (status, _json(result), error, finished_at, run_id),
        )
        return await cursor.fetchone() is not None


async def upsert_step(conn: Any, step: WorkflowStepRecord) -> None:
    async with conn.cursor() as cursor:
        await cursor.execute(
            """
            INSERT INTO workflow_steps (
                run_id, workflow_id, step_id, ordinal, kind, status,
                input_snapshot, output_snapshot, error, attempt,
                agent_request_id, started_at, finished_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (run_id, step_id) DO UPDATE SET
                status = EXCLUDED.status,
                input_snapshot = EXCLUDED.input_snapshot,
                output_snapshot = EXCLUDED.output_snapshot,
                error = EXCLUDED.error,
                attempt = EXCLUDED.attempt,
                -- Write-once in practice: a NULL never erases the id recorded
                -- when the step's request started, but a new id still updates.
                agent_request_id = COALESCE(
                    EXCLUDED.agent_request_id, workflow_steps.agent_request_id
                ),
                started_at = COALESCE(workflow_steps.started_at, EXCLUDED.started_at),
                finished_at = EXCLUDED.finished_at
            """,
            (
                step.run_id,
                step.workflow_id,
                step.step_id,
                step.ordinal,
                step.kind,
                step.status,
                _json(step.input_snapshot),
                _json(step.output_snapshot),
                step.error,
                step.attempt,
                step.agent_request_id,
                step.started_at,
                step.finished_at,
            ),
        )


async def append_step_event(
    conn: Any,
    *,
    run_id: str,
    workflow_id: str,
    step_id: str,
    event_type: str,
    at: float,
    attempt: int = 1,
    payload: dict[str, Any] | None = None,
) -> int:
    """Append one step lifecycle event, assigning the next per-step seq.

    Idempotent on ``(run_id, step_id, attempt, event_type)``: a rerun of the
    step after a crash re-appends the same transition and ON CONFLICT DO NOTHING makes it a
    no-op. Returns the seq of the (existing or newly inserted) event. Must run
    inside a transaction; the advisory lock serializes concurrent appends for the
    same step so seq stays gap-free.
    """
    async with conn.cursor() as cursor:
        await cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (f"{run_id}:{step_id}",),
        )
        await cursor.execute(
            """
            SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq
            FROM workflow_step_events
            WHERE run_id = %s AND step_id = %s
            """,
            (run_id, step_id),
        )
        row = await cursor.fetchone()
        seq = int(row["next_seq"]) if row is not None else 1
        await cursor.execute(
            """
            INSERT INTO workflow_step_events (
                run_id, workflow_id, step_id, attempt, event_type, seq, at, payload
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (run_id, step_id, attempt, event_type) DO NOTHING
            """,
            (
                run_id, workflow_id, step_id, attempt, event_type, seq, at,
                _json(payload or {}),
            ),
        )
        await cursor.execute(
            """
            SELECT seq FROM workflow_step_events
            WHERE run_id = %s AND step_id = %s AND attempt = %s AND event_type = %s
            """,
            (run_id, step_id, attempt, event_type),
        )
        existing = await cursor.fetchone()
        return int(existing["seq"]) if existing is not None else seq


# --- Row mapping -------------------------------------------------------------


def _run_from_row(row: dict[str, Any]) -> WorkflowRunRecord:
    return WorkflowRunRecord(
        run_id=row["run_id"],
        workflow_id=row["workflow_id"],
        status=row["status"],
        workflow_input=row.get("workflow_input") or {},
        definition=row.get("definition") or {},
        schedule_id=row.get("schedule_id"),
        carry=row.get("carry"),
        max_attempts=int(row.get("max_attempts") or 1),
        result=row.get("result"),
        error=row.get("error"),
        dedup_key=row.get("dedup_key"),
        origin_session_id=row.get("origin_session_id"),
        app_id=row.get("app_id"),
        policy_id=row.get("policy_id"),
        policy=row.get("policy"),
        created_at=float(row.get("created_at") or 0.0),
        started_at=_opt_float(row.get("started_at")),
        finished_at=_opt_float(row.get("finished_at")),
    )


def _step_from_row(row: dict[str, Any]) -> WorkflowStepRecord:
    return WorkflowStepRecord(
        run_id=row["run_id"],
        workflow_id=row["workflow_id"],
        step_id=row["step_id"],
        ordinal=int(row["ordinal"]),
        kind=row["kind"],
        status=row["status"],
        input_snapshot=row.get("input_snapshot"),
        output_snapshot=row.get("output_snapshot"),
        error=row.get("error"),
        attempt=int(row.get("attempt") or 1),
        agent_request_id=row.get("agent_request_id"),
        started_at=_opt_float(row.get("started_at")),
        finished_at=_opt_float(row.get("finished_at")),
    )


def _event_from_row(row: dict[str, Any]) -> WorkflowStepEventRecord:
    return WorkflowStepEventRecord(
        run_id=row["run_id"],
        workflow_id=row["workflow_id"],
        step_id=row["step_id"],
        attempt=int(row.get("attempt") or 1),
        event_type=row["event_type"],
        seq=int(row["seq"]),
        at=float(row["at"]),
        payload=row.get("payload") or {},
    )


def _opt_float(value: Any) -> float | None:
    return None if value is None else float(value)


def _schedule_from_row(row: dict[str, Any]) -> WorkflowScheduleRecord:
    return WorkflowScheduleRecord(
        schedule_id=row["schedule_id"],
        workflow_id=row["workflow_id"],
        cron=row["cron"],
        status=row["status"],
        definition=row.get("definition") or {},
        workflow_input=row.get("workflow_input") or {},
        max_attempts=int(row.get("max_attempts") or 1),
        until=_opt_float(row.get("until")),
        end_reason=row.get("end_reason"),
        next_fire_at=_opt_float(row.get("next_fire_at")),
        fires=int(row.get("fires") or 0),
        failures=int(row.get("failures") or 0),
        last_run_id=row.get("last_run_id"),
        settled_run_id=row.get("settled_run_id"),
        last_output=row.get("last_output"),
        origin_session_id=row.get("origin_session_id"),
        app_id=row.get("app_id"),
        policy_id=row.get("policy_id"),
        dedup_key=row.get("dedup_key"),
        created_at=float(row.get("created_at") or 0.0),
        ended_at=_opt_float(row.get("ended_at")),
    )


class ScheduleDeduplicatedError(RuntimeError):
    """An active or paused schedule already has the workflow's dedup key."""

    def __init__(self, schedule_id: str) -> None:
        self.schedule_id = schedule_id
        super().__init__(
            f"workflow schedule '{schedule_id}' is already open for this dedup key"
        )


# The schedule fields a conditional update may set.
_SCHEDULE_UPDATABLE = frozenset(
    {
        "status", "end_reason", "next_fire_at", "failures", "last_output",
        "settled_run_id", "ended_at", "cron", "until", "workflow_input", "max_attempts",
    }
)
_SCHEDULE_JSON = frozenset({"last_output", "workflow_input"})


# --- Store wrapper -----------------------------------------------------------


class WorkflowStore:
    """Pool-owning Postgres store for workflow runs, steps, and step events."""

    def __init__(self, database_url: str) -> None:
        resolved = str(database_url or "").strip()
        if not resolved:
            raise ValueError("database_url is required")
        self._database_url = resolved
        self._pool: Any = None
        self._open_lock = asyncio.Lock()
        # Runs execute in the host, through this store, so a step event or a
        # finished run wakes the run's event streams in memory.
        self._run_waiters: dict[str, set[asyncio.Event]] = {}

    async def open(self) -> None:
        if self._pool is not None:
            return
        async with self._open_lock:
            if self._pool is not None:
                return
            self._pool = await acquire_pool(self._database_url)

    def register_run_waiter(self, run_id: str) -> asyncio.Event:
        """An event set when the run gets a step event or finishes."""
        waiter = asyncio.Event()
        self._run_waiters.setdefault(run_id, set()).add(waiter)
        return waiter

    def unregister_run_waiter(self, run_id: str, waiter: asyncio.Event) -> None:
        waiters = self._run_waiters.get(run_id)
        if waiters:
            waiters.discard(waiter)
            if not waiters:
                del self._run_waiters[run_id]

    def _wake_run(self, run_id: str) -> None:
        for waiter in self._run_waiters.get(run_id, ()):
            waiter.set()

    async def close(self) -> None:
        if self._pool is not None:
            self._pool = None
            await release_pool(self._database_url)

    async def create_run(self, run: WorkflowRunRecord) -> None:
        await self.open()
        async with self._pool.connection() as conn:
            async with conn.transaction():
                await insert_run(conn, run)

    async def mark_run_started(self, run_id: str, started_at: float) -> bool:
        await self.open()
        async with self._pool.connection() as conn:
            async with conn.transaction():
                started = await mark_run_started(conn, run_id, started_at)
        self._wake_run(run_id)
        return started

    async def finish_run(
        self,
        run_id: str,
        *,
        status: str,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        finished_at: float,
    ) -> bool:
        await self.open()
        async with self._pool.connection() as conn:
            async with conn.transaction():
                finished = await finish_run(
                    conn,
                    run_id,
                    status=status,
                    result=result,
                    error=error,
                    finished_at=finished_at,
                )
        self._wake_run(run_id)
        return finished

    async def upsert_step(self, step: WorkflowStepRecord) -> None:
        await self.open()
        async with self._pool.connection() as conn:
            async with conn.transaction():
                await upsert_step(conn, step)

    async def append_step_event(
        self,
        *,
        run_id: str,
        workflow_id: str,
        step_id: str,
        event_type: str,
        at: float,
        attempt: int = 1,
        payload: dict[str, Any] | None = None,
    ) -> int:
        await self.open()
        async with self._pool.connection() as conn:
            async with conn.transaction():
                seq = await append_step_event(
                    conn,
                    run_id=run_id,
                    workflow_id=workflow_id,
                    step_id=step_id,
                    event_type=event_type,
                    at=at,
                    attempt=attempt,
                    payload=payload,
                )
        self._wake_run(run_id)
        return seq

    async def list_unfinished_runs(self, run_id_prefix: str) -> list[WorkflowRunRecord]:
        """Queued and running runs whose id starts with ``run_id_prefix``, oldest first."""
        await self.open()
        async with self._pool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    """
                    SELECT * FROM workflow_runs
                    WHERE status IN ('queued', 'running') AND starts_with(run_id, %s)
                    ORDER BY created_at, run_id
                    """,
                    (run_id_prefix,),
                )
                rows = await cursor.fetchall()
        return [_run_from_row(row) for row in rows]

    async def count_recovery(self, run_id: str) -> int:
        """Count one more recovery of the run and return the total."""
        await self.open()
        async with self._pool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    """
                    UPDATE workflow_runs SET recoveries = recoveries + 1
                    WHERE run_id = %s RETURNING recoveries
                    """,
                    (run_id,),
                )
                row = await cursor.fetchone()
        return int(row["recoveries"]) if row is not None else 0

    async def requeue_run(self, run_id: str) -> None:
        """Put a finished run back in the queue, clearing its outcome."""
        await self.open()
        async with self._pool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    """
                    UPDATE workflow_runs
                    SET status = %s, error = NULL, finished_at = NULL
                    WHERE run_id = %s
                    """,
                    (RUN_QUEUED, run_id),
                )

    async def get_run(self, run_id: str) -> WorkflowRunRecord | None:
        await self.open()
        async with self._pool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    "SELECT * FROM workflow_runs WHERE run_id = %s", (run_id,)
                )
                row = await cursor.fetchone()
        return _run_from_row(row) if row is not None else None

    async def get_latest_runs(
        self, workflow_ids: list[str]
    ) -> dict[str, WorkflowRunRecord]:
        """Return the newest stored run for each requested workflow."""
        resolved_ids = [str(workflow_id).strip() for workflow_id in workflow_ids]
        resolved_ids = [workflow_id for workflow_id in resolved_ids if workflow_id]
        if not resolved_ids:
            return {}
        await self.open()
        async with self._pool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    """
                    SELECT DISTINCT ON (workflow_id) *
                    FROM workflow_runs
                    WHERE workflow_id = ANY(%s)
                    ORDER BY workflow_id, created_at DESC, run_id DESC
                    """,
                    (resolved_ids,),
                )
                rows = await cursor.fetchall()
        records = [_run_from_row(row) for row in rows]
        return {record.workflow_id: record for record in records}

    async def list_runs(
        self,
        workflow_id: str | None,
        *,
        status: str | None = None,
        start_time: float | None = None,
        end_time: float | None = None,
        limit: int = 50,
        offset: int = 0,
        sort_desc: bool = True,
        origin_session_id: str | None = None,
        schedule_id: str | None = None,
    ) -> list[WorkflowRunRecord]:
        """Runs newest (or oldest) first; every workflow's when ``workflow_id`` is
        None. ``origin_session_id`` keeps the runs that session started,
        ``schedule_id`` the runs that schedule fired."""
        await self.open()
        clauses = ["TRUE"]
        params: list[Any] = []
        if workflow_id is not None:
            clauses.append("workflow_id = %s")
            params.append(workflow_id)
        if schedule_id is not None:
            clauses.append("schedule_id = %s")
            params.append(schedule_id)
        if origin_session_id is not None:
            clauses.append("origin_session_id = %s")
            params.append(origin_session_id)
        if status is not None:
            clauses.append("status = %s")
            params.append(status)
        if start_time is not None:
            clauses.append("created_at >= %s")
            params.append(start_time)
        if end_time is not None:
            clauses.append("created_at <= %s")
            params.append(end_time)
        order = "DESC" if sort_desc else "ASC"
        params.extend([max(1, int(limit)), max(0, int(offset))])
        query = (
            "SELECT * FROM workflow_runs WHERE "
            + " AND ".join(clauses)
            + f" ORDER BY created_at {order}, run_id {order} LIMIT %s OFFSET %s"
        )
        async with self._pool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(query, tuple(params))
                rows = await cursor.fetchall()
        return [_run_from_row(row) for row in rows]

    async def list_session_runs(
        self, origin_session_id: str, *, limit: int = 20
    ) -> list[WorkflowRunRecord]:
        """The runs a session started, newest first."""
        await self.open()
        async with self._pool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    """
                    SELECT * FROM workflow_runs WHERE origin_session_id = %s
                    ORDER BY created_at DESC, run_id DESC LIMIT %s
                    """,
                    (origin_session_id, max(1, int(limit))),
                )
                rows = await cursor.fetchall()
        return [_run_from_row(row) for row in rows]

    async def list_finished_runs(
        self, *, after_seq: int = 0, limit: int = 200
    ) -> list[dict[str, Any]]:
        """Runs that finished after ``after_seq``, in finish order.

        Each item is ``{"run": WorkflowRunRecord, "finished_seq": int}``.
        """
        await self.open()
        async with self._pool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    """
                    SELECT * FROM workflow_runs
                    WHERE finished_seq > %s
                    ORDER BY finished_seq ASC
                    LIMIT %s
                    """,
                    (int(after_seq), max(1, int(limit))),
                )
                rows = await cursor.fetchall()
        return [
            {"run": _run_from_row(row), "finished_seq": int(row["finished_seq"])}
            for row in rows
        ]

    async def latest_finished_seq(self) -> int:
        """The highest ``finished_seq`` of any run; 0 before a run finishes."""
        await self.open()
        async with self._pool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    "SELECT COALESCE(MAX(finished_seq), 0) AS seq FROM workflow_runs"
                )
                row = await cursor.fetchone()
        return int(row["seq"])

    async def get_run_steps(self, run_id: str) -> list[WorkflowStepRecord]:
        """The run's steps, in step order."""
        await self.open()
        async with self._pool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    "SELECT * FROM workflow_steps WHERE run_id = %s ORDER BY ordinal",
                    (run_id,),
                )
                rows = await cursor.fetchall()
        return [_step_from_row(row) for row in rows]

    async def list_step_events(
        self,
        run_id: str,
        *,
        step_id: str | None = None,
        after_seq: int = 0,
    ) -> list[WorkflowStepEventRecord]:
        await self.open()
        clauses = ["run_id = %s"]
        params: list[Any] = [run_id]
        if step_id is not None:
            clauses.append("step_id = %s")
            params.append(step_id)
            clauses.append("seq > %s")
            params.append(max(0, int(after_seq)))
        query = (
            "SELECT * FROM workflow_step_events WHERE "
            + " AND ".join(clauses)
            + " ORDER BY at, step_id, seq"
        )
        async with self._pool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(query, tuple(params))
                rows = await cursor.fetchall()
        return [_event_from_row(row) for row in rows]

    # --- Schedules -----------------------------------------------------------

    async def create_schedule(self, schedule: WorkflowScheduleRecord) -> None:
        """Insert the schedule, or raise ``ScheduleDeduplicatedError``."""
        await self.open()
        async with self._pool.connection() as conn:
            async with conn.transaction():
                async with conn.cursor() as cursor:
                    await cursor.execute(
                        """
                        INSERT INTO workflow_schedules (
                            schedule_id, workflow_id, definition, workflow_input,
                            max_attempts, cron, until, status, next_fire_at,
                            origin_session_id, app_id, policy_id, dedup_key, created_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT DO NOTHING
                        RETURNING schedule_id
                        """,
                        (
                            schedule.schedule_id,
                            schedule.workflow_id,
                            _json(schedule.definition or {}),
                            _json(schedule.workflow_input or {}),
                            schedule.max_attempts,
                            schedule.cron,
                            schedule.until,
                            schedule.status,
                            schedule.next_fire_at,
                            schedule.origin_session_id,
                            schedule.app_id,
                            schedule.policy_id,
                            schedule.dedup_key,
                            schedule.created_at,
                        ),
                    )
                    if await cursor.fetchone() is not None or schedule.dedup_key is None:
                        return
                    await cursor.execute(
                        """
                        SELECT schedule_id FROM workflow_schedules
                        WHERE workflow_id = %s AND dedup_key = %s
                          AND status IN ('active', 'paused')
                        """,
                        (schedule.workflow_id, schedule.dedup_key),
                    )
                    row = await cursor.fetchone()
                    if row is not None:
                        raise ScheduleDeduplicatedError(str(row["schedule_id"]))

    async def get_schedule(self, schedule_id: str) -> WorkflowScheduleRecord | None:
        await self.open()
        async with self._pool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    "SELECT * FROM workflow_schedules WHERE schedule_id = %s",
                    (schedule_id,),
                )
                row = await cursor.fetchone()
        return _schedule_from_row(row) if row is not None else None

    async def list_schedules(
        self,
        *,
        workflow_id: str | None = None,
        origin_session_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[WorkflowScheduleRecord]:
        """Schedules, newest first."""
        await self.open()
        clauses = ["TRUE"]
        params: list[Any] = []
        for column, value in (
            ("workflow_id", workflow_id),
            ("origin_session_id", origin_session_id),
            ("status", status),
        ):
            if value is not None:
                clauses.append(f"{column} = %s")
                params.append(value)
        params.extend([max(1, int(limit)), max(0, int(offset))])
        query = (
            "SELECT * FROM workflow_schedules WHERE "
            + " AND ".join(clauses)
            + " ORDER BY created_at DESC, schedule_id DESC LIMIT %s OFFSET %s"
        )
        async with self._pool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(query, tuple(params))
                rows = await cursor.fetchall()
        return [_schedule_from_row(row) for row in rows]

    async def list_due_schedules(
        self, schedule_id_prefix: str, now: float
    ) -> list[WorkflowScheduleRecord]:
        """Active schedules under ``schedule_id_prefix`` due by ``now``, soonest first."""
        await self.open()
        async with self._pool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    """
                    SELECT * FROM workflow_schedules
                    WHERE status = 'active' AND next_fire_at <= %s
                      AND starts_with(schedule_id, %s)
                    ORDER BY next_fire_at, schedule_id
                    """,
                    (now, schedule_id_prefix),
                )
                rows = await cursor.fetchall()
        return [_schedule_from_row(row) for row in rows]

    async def next_fire_due_at(self, schedule_id_prefix: str) -> float | None:
        """When the soonest active schedule under the prefix is due, if any."""
        await self.open()
        async with self._pool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    """
                    SELECT MIN(next_fire_at) AS due FROM workflow_schedules
                    WHERE status = 'active' AND starts_with(schedule_id, %s)
                    """,
                    (schedule_id_prefix,),
                )
                row = await cursor.fetchone()
        return _opt_float(row["due"]) if row is not None else None

    async def list_unsettled_schedules(
        self, schedule_id_prefix: str
    ) -> list[WorkflowScheduleRecord]:
        """Open schedules whose last run ended but was never settled."""
        await self.open()
        async with self._pool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    """
                    SELECT s.* FROM workflow_schedules s
                    JOIN workflow_runs r ON r.run_id = s.last_run_id
                    WHERE s.status IN ('active', 'paused')
                      AND starts_with(s.schedule_id, %s)
                      AND s.settled_run_id IS DISTINCT FROM s.last_run_id
                      AND r.status IN ('completed', 'failed', 'cancelled')
                    ORDER BY s.created_at, s.schedule_id
                    """,
                    (schedule_id_prefix,),
                )
                rows = await cursor.fetchall()
        return [_schedule_from_row(row) for row in rows]

    async def fire_schedule(
        self,
        schedule_id: str,
        *,
        now: float,
        make_run: Callable[[WorkflowScheduleRecord], WorkflowRunRecord],
    ) -> WorkflowRunRecord | None:
        """Write the schedule's next run and clear its due time, in one transaction.

        Fires only an active schedule due by ``now``; otherwise returns None.
        ``make_run`` builds the run from the locked schedule row, so its run
        number counts from the row's ``fires``.
        """
        await self.open()
        async with self._pool.connection() as conn:
            async with conn.transaction():
                async with conn.cursor() as cursor:
                    await cursor.execute(
                        """
                        SELECT * FROM workflow_schedules WHERE schedule_id = %s
                        FOR UPDATE
                        """,
                        (schedule_id,),
                    )
                    row = await cursor.fetchone()
                    if row is None:
                        return None
                    schedule = _schedule_from_row(row)
                    if (
                        schedule.status != SCHEDULE_ACTIVE
                        or schedule.next_fire_at is None
                        or schedule.next_fire_at > now
                    ):
                        return None
                    run = make_run(schedule)
                    await insert_run(conn, run)
                    await cursor.execute(
                        """
                        UPDATE workflow_schedules
                        SET next_fire_at = NULL, fires = fires + 1, last_run_id = %s
                        WHERE schedule_id = %s
                        """,
                        (run.run_id, schedule_id),
                    )
        return run

    async def update_schedule(
        self,
        schedule_id: str,
        *,
        statuses: frozenset[str] | set[str],
        values: dict[str, Any],
        unsettled_run_id: str | None = None,
        expected: dict[str, Any] | None = None,
    ) -> WorkflowScheduleRecord | None:
        """Set ``values`` on the schedule if its status is in ``statuses``.

        With ``unsettled_run_id``, only while that run is the schedule's last
        run and not yet settled. With ``expected``, only while each of those
        columns still holds its value. Returns the updated schedule, or None
        when a condition didn't hold.
        """
        unknown = set(values) - _SCHEDULE_UPDATABLE
        if unknown:
            raise ValueError(f"schedule fields can't be updated: {sorted(unknown)}")
        await self.open()
        assignments = ", ".join(f"{column} = %s" for column in values)
        params: list[Any] = [
            _json(value) if column in _SCHEDULE_JSON else value
            for column, value in values.items()
        ]
        clauses = ["schedule_id = %s", "status = ANY(%s)"]
        params.extend([schedule_id, list(statuses)])
        if unsettled_run_id is not None:
            clauses.append("last_run_id = %s")
            clauses.append("settled_run_id IS DISTINCT FROM %s")
            params.extend([unsettled_run_id, unsettled_run_id])
        for column, value in (expected or {}).items():
            if column not in _SCHEDULE_UPDATABLE:
                raise ValueError(f"schedule field can't be matched: {column}")
            clauses.append(f"{column} IS NOT DISTINCT FROM %s")
            params.append(_json(value) if column in _SCHEDULE_JSON else value)
        async with self._pool.connection() as conn:
            async with conn.transaction():
                async with conn.cursor() as cursor:
                    await cursor.execute(
                        f"UPDATE workflow_schedules SET {assignments} WHERE "
                        + " AND ".join(clauses)
                        + " RETURNING *",
                        tuple(params),
                    )
                    row = await cursor.fetchone()
        return _schedule_from_row(row) if row is not None else None


__all__ = [
    "END_CANCELLED",
    "END_DONE",
    "END_FAILED",
    "END_UNTIL",
    "SCHEDULE_ACTIVE",
    "SCHEDULE_ENDED",
    "SCHEDULE_OPEN",
    "SCHEDULE_PAUSED",
    "ScheduleDeduplicatedError",
    "WorkflowScheduleRecord",
    "RUN_ACTIVE",
    "RUN_QUEUED",
    "RUN_RUNNING",
    "RUN_COMPLETED",
    "RUN_FAILED",
    "RUN_CANCELLED",
    "RUN_TERMINAL",
    "STEP_PENDING",
    "STEP_RUNNING",
    "STEP_COMPLETED",
    "STEP_FAILED",
    "STEP_EVENT_STARTED",
    "STEP_EVENT_COMPLETED",
    "STEP_EVENT_FAILED",
    "STEP_EVENT_RETRIED",
    "WorkflowRunRecord",
    "WorkflowStepRecord",
    "WorkflowStepEventRecord",
    "WorkflowStore",
    "insert_run",
    "mark_run_started",
    "finish_run",
    "upsert_step",
    "append_step_event",
]
