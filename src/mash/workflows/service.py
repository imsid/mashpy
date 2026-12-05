"""Workflow orchestration service."""

from __future__ import annotations

import asyncio
import datetime as dt
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, AsyncIterator

from pydantic import ValidationError

from mash.policies import validate_policy_id
from mash.runtime.requests import validate_app_id, validate_policy_snapshot

from .definition import (
    CodeStepRef,
    DefinitionError,
    WorkflowDefinition,
    load_definition,
    schema_errors,
    schema_for,
    steps_use_identity,
    validate_definition,
)
from .engine import WorkflowRunner
from .registry import WorkflowRegistry
from .runs import make_run_id, make_schedule_id
from .schedule import WorkflowScheduleError, next_fire_at, validate_schedule
from .spec import WorkflowSpec
from .store import (
    END_CANCELLED,
    END_UNTIL,
    RUN_CANCELLED,
    RUN_COMPLETED,
    RUN_QUEUED,
    RUN_TERMINAL,
    SCHEDULE_ACTIVE,
    SCHEDULE_ENDED,
    SCHEDULE_OPEN,
    SCHEDULE_PAUSED,
    RunDeduplicatedError,
    ScheduleDeduplicatedError,
    WorkflowRunRecord,
    WorkflowScheduleRecord,
)

# The most attempts a run may give each step.
MAX_STEP_ATTEMPTS = 5

# An edit leaves a field it doesn't name as it is; None is a value (no end).
UNSET: Any = object()

if TYPE_CHECKING:
    from mash.runtime.host.host import Host

# A run's event stream sends a keep-alive comment after this long without a
# step event.
KEEPALIVE_SECONDS = 15.0


@dataclass
class WorkflowRun:
    """One workflow invocation projected for public workflow APIs."""

    run_id: str
    workflow_id: str
    dedup_key: str | None
    status: str
    created_at: float
    started_at: float | None = None
    finished_at: float | None = None
    error: str | None = None
    workflow_input: dict[str, Any] | None = None
    origin_session_id: str | None = None
    app_id: str | None = None
    policy_id: str | None = None
    result: dict[str, Any] | None = None
    # The schedule that fired the run; None for a one-off run.
    schedule_id: str | None = None
    max_attempts: int = 1
    steps: list[dict[str, Any]] | None = None
    # The steps the run stored and executes; only on a single-run read.
    definition: dict[str, Any] | None = None


@dataclass
class WorkflowSchedule:
    """One workflow schedule projected for public workflow APIs."""

    schedule_id: str
    workflow_id: str
    cron: str
    status: str
    created_at: float
    until: float | None = None
    end_reason: str | None = None
    next_fire_at: float | None = None
    fires: int = 0
    failures: int = 0
    last_run_id: str | None = None
    last_output: dict[str, Any] | None = None
    workflow_input: dict[str, Any] | None = None
    max_attempts: int = 1
    dedup_key: str | None = None
    origin_session_id: str | None = None
    app_id: str | None = None
    policy_id: str | None = None
    ended_at: float | None = None
    # Its newest runs and the steps each run copies; only on a single read.
    runs: list[WorkflowRun] | None = None
    definition: dict[str, Any] | None = None


@dataclass
class WorkflowStreamEvent:
    """One public workflow SSE event."""

    event: str
    data: dict[str, Any]
    comment: str | None = None


class WorkflowNotFoundError(LookupError):
    """Raised when a requested workflow is not registered."""


class WorkflowInputValidationError(ValueError):
    """Raised when workflow input does not satisfy the published input model."""

    def __init__(
        self,
        workflow_id: str,
        errors: list[dict[str, Any]],
    ) -> None:
        self.workflow_id = workflow_id
        self.errors = errors
        super().__init__(f"workflow '{workflow_id}' input validation failed")


class WorkflowIdentityRequiredError(ValueError):
    """Raised when a run of a workflow that uses agents names no app or policy."""

    def __init__(self, workflow_id: str) -> None:
        self.workflow_id = workflow_id
        super().__init__(
            f"workflow '{workflow_id}' submits agent requests or uses the sandbox, "
            "so a run requires an app_id and a policy_id"
        )


class WorkflowResumeNotSupportedError(RuntimeError):
    """Raised when a run cannot be resumed: it completed, or a schedule fired it."""

    def __init__(self, run_id: str, status: str, message: str) -> None:
        self.run_id = run_id
        self.status = status
        super().__init__(message)


class WorkflowDefinitionError(ValueError):
    """Raised when a workflow's definition can't run, as asked."""

    def __init__(self, workflow_id: str, message: str) -> None:
        self.workflow_id = workflow_id
        super().__init__(f"workflow '{workflow_id}' can't run: {message}")


class WorkflowScheduleEndedError(RuntimeError):
    """Raised when an ended schedule is paused or resumed."""

    def __init__(self, schedule_id: str) -> None:
        self.schedule_id = schedule_id
        super().__init__(f"workflow schedule '{schedule_id}' has ended")


class DuplicateWorkflowScheduleError(RuntimeError):
    """Raised when the same workflow dedup key already has an open schedule."""

    def __init__(
        self, workflow_id: str, dedup_key: str, existing_schedule: "WorkflowSchedule"
    ) -> None:
        self.workflow_id = workflow_id
        self.dedup_key = dedup_key
        self.existing_schedule = existing_schedule
        super().__init__(
            f"workflow '{workflow_id}' already has an open schedule for dedup key '{dedup_key}'"
        )


class DuplicateWorkflowRunError(RuntimeError):
    """Raised when the same workflow dedup key is already active."""

    def __init__(self, workflow_id: str, dedup_key: str, existing_run: WorkflowRun) -> None:
        self.workflow_id = workflow_id
        self.dedup_key = dedup_key
        self.existing_run = existing_run
        super().__init__(
            f"workflow '{workflow_id}' already has an active run for dedup key '{dedup_key}'"
        )


class WorkflowService:
    """Host-level workflow execution service.

    A run's row is written when it is submitted, so every run, queued or not,
    is read from the workflow store.
    """

    def __init__(
        self,
        workflow_registry: WorkflowRegistry,
        host: "Host",
        *,
        runner_id: str,
    ) -> None:
        self._workflow_registry = workflow_registry
        self._host = host
        self._runner_id = str(runner_id or "").strip()
        if not self._runner_id:
            raise ValueError("runner_id is required")
        self._runner = WorkflowRunner(host, runner_id=self._runner_id)

    async def recover(self) -> None:
        """Continue this deployment's unfinished runs. The host calls it on start."""
        await self._runner.recover()

    async def close(self) -> None:
        await self._runner.close()

    def _has_agent(self, agent_id: str) -> bool:
        getter = getattr(self._host, "get_registered_agent_spec", None)
        return callable(getter) and getter(agent_id) is not None

    def _workflow_store(self) -> Any | None:
        getter = getattr(self._host, "get_workflow_store", None)
        return getter() if callable(getter) else None

    async def list_workflows(self) -> list[dict[str, Any]]:
        workflows = self._workflow_registry.list()
        workflow_ids = [workflow.workflow_id for workflow in workflows]
        latest_runs: dict[str, Any] = {}
        history_available = False
        store = self._workflow_store()
        if store is not None:
            try:
                latest_runs = await store.get_latest_runs(workflow_ids)
                history_available = True
            except Exception:
                # Definition discovery remains usable when the optional run
                # history lookup is temporarily unavailable.
                latest_runs = {}
        return [
            self._serialize_workflow_summary(
                workflow,
                latest_run=latest_runs.get(workflow.workflow_id),
                history_available=history_available,
            )
            for workflow in workflows
        ]

    async def get_workflow_definition(self, workflow_id: str) -> dict[str, Any]:
        """Return the complete registered definition projection for one workflow."""
        resolved_workflow_id = str(workflow_id or "").strip()
        if not resolved_workflow_id:
            raise ValueError("workflow_id is required")
        return self._serialize_workflow_definition(
            self._require_workflow(resolved_workflow_id)
        )

    async def list_runs(
        self,
        workflow_id: str | None,
        *,
        status: str | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        limit: int = 50,
        offset: int = 0,
        sort_desc: bool = True,
        origin_session_id: str | None = None,
        schedule_id: str | None = None,
    ) -> list[WorkflowRun]:
        """Stored runs: one workflow's, or every workflow's when ``workflow_id``
        is None. A composed workflow isn't registered, but its runs are listed.
        ``origin_session_id`` keeps the runs that session started,
        ``schedule_id`` the runs that schedule fired."""
        resolved_workflow_id = None
        if workflow_id is not None:
            resolved_workflow_id = str(workflow_id).strip()
            if not resolved_workflow_id:
                raise ValueError("workflow_id is required")
        store = self._workflow_store()
        if store is None:
            return []
        records = await store.list_runs(
            resolved_workflow_id,
            status=_normalize_optional_text(status),
            start_time=_parse_time_filter(start_time),
            end_time=_parse_time_filter(end_time),
            limit=max(1, int(limit)),
            offset=max(0, int(offset)),
            sort_desc=bool(sort_desc),
            origin_session_id=_normalize_optional_text(origin_session_id),
            schedule_id=_normalize_optional_text(schedule_id),
        )
        return [_run_from_record(record) for record in records]

    def _prepare(
        self,
        workflow: "str | WorkflowDefinition",
        *,
        workflow_input: dict[str, Any],
        app_id: str | None,
        policy_id: str | None,
        max_attempts: int,
        scheduled: bool,
    ) -> tuple[str, WorkflowDefinition]:
        """Check a run or schedule of ``workflow`` can start; its id and definition."""
        if isinstance(workflow, WorkflowDefinition):
            definition = workflow
            resolved_workflow_id = _composed_workflow_id(definition.workflow_id)
            if resolved_workflow_id in {w.workflow_id for w in self._workflow_registry.list()}:
                raise WorkflowDefinitionError(
                    resolved_workflow_id, "a composed workflow can't reuse a registered id"
                )
            input_model = None
        else:
            resolved_workflow_id = str(workflow or "").strip()
            if not resolved_workflow_id:
                raise ValueError("workflow_id is required")
            spec = self._require_workflow(resolved_workflow_id)
            definition = WorkflowDefinition.from_spec(spec)
            input_model = spec.input_model
        if app_id is not None:
            validate_app_id(app_id)
        if policy_id is not None:
            validate_policy_id(policy_id)
        try:
            steps = validate_definition(
                definition,
                self._workflow_registry,
                has_agent=self._has_agent,
                scheduled=scheduled,
            )
        except DefinitionError as exc:
            raise WorkflowDefinitionError(resolved_workflow_id, str(exc)) from exc
        if steps_use_identity(steps) and (app_id is None or policy_id is None):
            raise WorkflowIdentityRequiredError(resolved_workflow_id)
        if input_model is not None:
            try:
                input_model.model_validate(workflow_input)
            except ValidationError as exc:
                raise WorkflowInputValidationError(
                    resolved_workflow_id,
                    exc.errors(include_url=False, include_context=False),
                ) from exc
        elif definition.input_schema is not None:
            errors = schema_errors(workflow_input, definition.input_schema)
            if errors:
                raise WorkflowInputValidationError(resolved_workflow_id, errors)
        if isinstance(max_attempts, bool) or not isinstance(max_attempts, int):
            raise ValueError("max_attempts must be an integer")
        if not 1 <= max_attempts <= MAX_STEP_ATTEMPTS:
            raise ValueError(f"max_attempts must be between 1 and {MAX_STEP_ATTEMPTS}")
        return resolved_workflow_id, definition

    def _require_store(self) -> Any:
        store = self._workflow_store()
        if store is None:
            raise RuntimeError("the workflow store is not open; start the host first")
        return store

    async def start_run(
        self,
        workflow: "str | WorkflowDefinition",
        *,
        workflow_input: dict[str, Any] | None = None,
        max_attempts: int = 1,
        dedup_key: str | None = None,
        origin_session_id: str | None = None,
        app_id: str | None = None,
        policy_id: str | None = None,
        policy: dict[str, Any] | None = None,
    ) -> WorkflowRun:
        """Start one run for an app under a policy, and return without waiting.

        ``workflow`` is a registered workflow id, or a composed
        :class:`WorkflowDefinition` (the companion's, through the host relay),
        which runs without being registered. Both app and policy are required
        when the workflow uses agents or the sandbox. The run snapshots the
        policy now, or takes ``policy`` as its snapshot (a run the companion
        starts takes its request's), and keeps it on resume. Raises
        ``PolicyNotFoundError`` for an unknown policy.

        ``max_attempts`` is how many attempts each step gets before the run
        fails. When the run ends, the host posts its exit event to
        ``origin_session_id``, if given. To repeat a workflow, create a
        schedule (:meth:`create_schedule`).
        """
        normalized_dedup_key = _normalize_optional_text(dedup_key)
        normalized_workflow_input = _normalize_workflow_input(workflow_input)
        resolved_workflow_id, definition = self._prepare(
            workflow,
            workflow_input=normalized_workflow_input,
            app_id=app_id,
            policy_id=policy_id,
            max_attempts=max_attempts,
            scheduled=False,
        )
        store = self._require_store()
        if policy_id is None:
            snapshot = None
        elif policy is not None:
            snapshot = validate_policy_snapshot(policy)
        else:
            snapshot = await self._host.read_policy(policy_id)

        record = WorkflowRunRecord(
            run_id=make_run_id(self._runner_id, resolved_workflow_id),
            workflow_id=resolved_workflow_id,
            status=RUN_QUEUED,
            workflow_input=normalized_workflow_input,
            definition=definition.model_dump(mode="json"),
            max_attempts=max_attempts,
            dedup_key=normalized_dedup_key,
            origin_session_id=_normalize_optional_text(origin_session_id),
            app_id=app_id,
            policy_id=policy_id,
            policy=snapshot,
            created_at=time.time(),
        )
        try:
            await store.create_run(record)
        except RunDeduplicatedError as exc:
            existing = await store.get_run(exc.run_id)
            raise DuplicateWorkflowRunError(
                resolved_workflow_id,
                normalized_dedup_key or "",
                _run_from_record(existing)
                if existing is not None
                else WorkflowRun(
                    run_id=exc.run_id,
                    workflow_id=resolved_workflow_id,
                    dedup_key=normalized_dedup_key,
                    status="running",
                    created_at=time.time(),
                ),
            ) from exc
        await self._runner.start(record)
        return _run_from_record(record)

    async def create_schedule(
        self,
        workflow: "str | WorkflowDefinition",
        *,
        cron: str,
        until: float | None = None,
        run_now: bool = False,
        workflow_input: dict[str, Any] | None = None,
        max_attempts: int = 1,
        dedup_key: str | None = None,
        origin_session_id: str | None = None,
        app_id: str | None = None,
        policy_id: str | None = None,
    ) -> WorkflowSchedule:
        """Schedule ``workflow`` to run at the times of ``cron`` (UTC).

        The first run is due at the first cron time from now, or at once with
        ``run_now``. Each next run is due at the first cron time after the
        previous one ended. The schedule ends when a run's last step outputs
        ``done: true``, when the next cron time falls after ``until``, or when
        it is cancelled; it pauses after failed runs in a row. The last step
        must declare ``done``, ``notify`` or both. Each run reads the policy
        when it starts; the policy must exist now (``PolicyNotFoundError``).
        Bounds: see :mod:`mash.workflows.schedule`.
        """
        normalized_dedup_key = _normalize_optional_text(dedup_key)
        normalized_workflow_input = _normalize_workflow_input(workflow_input)
        now = time.time()
        timing = validate_schedule(cron, until, now=now)
        resolved_workflow_id, definition = self._prepare(
            workflow,
            workflow_input=normalized_workflow_input,
            app_id=app_id,
            policy_id=policy_id,
            max_attempts=max_attempts,
            scheduled=True,
        )
        store = self._require_store()
        if policy_id is not None:
            await self._host.read_policy(policy_id)
        record = WorkflowScheduleRecord(
            schedule_id=make_schedule_id(self._runner_id, resolved_workflow_id),
            workflow_id=resolved_workflow_id,
            cron=timing["cron"],
            until=timing["until"],
            status=SCHEDULE_ACTIVE,
            definition=definition.model_dump(mode="json"),
            workflow_input=normalized_workflow_input,
            max_attempts=max_attempts,
            next_fire_at=now if run_now else next_fire_at(timing["cron"], now),
            origin_session_id=_normalize_optional_text(origin_session_id),
            app_id=app_id,
            policy_id=policy_id,
            dedup_key=normalized_dedup_key,
            created_at=now,
        )
        if record.until is not None and record.next_fire_at > record.until:  # type: ignore[operator]
            raise WorkflowScheduleError("the schedule's first run would fall after until")
        try:
            await store.create_schedule(record)
        except ScheduleDeduplicatedError as exc:
            existing = await store.get_schedule(exc.schedule_id)
            raise DuplicateWorkflowScheduleError(
                resolved_workflow_id,
                normalized_dedup_key or "",
                _schedule_from_record(existing if existing is not None else record),
            ) from exc
        if run_now:
            await self._runner.fire(record.schedule_id, now=now)
        self._runner.wake()
        return await self.get_schedule(record.schedule_id)

    async def list_schedules(
        self,
        *,
        workflow_id: str | None = None,
        origin_session_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[WorkflowSchedule]:
        """Schedules, newest first, filtered by workflow, session or status."""
        store = self._workflow_store()
        if store is None:
            return []
        records = await store.list_schedules(
            workflow_id=_normalize_optional_text(workflow_id),
            origin_session_id=_normalize_optional_text(origin_session_id),
            status=_normalize_optional_text(status),
            limit=max(1, int(limit)),
            offset=max(0, int(offset)),
        )
        return [_schedule_from_record(record) for record in records]

    async def get_schedule(self, schedule_id: str, *, runs: int = 20) -> WorkflowSchedule:
        """One schedule with its newest runs and the definition its runs copy."""
        record = await self._require_schedule(schedule_id)
        schedule = _schedule_from_record(record)
        schedule.definition = self._serialize_run_definition(record.definition)
        schedule.runs = await self.list_runs(
            None, schedule_id=record.schedule_id, limit=max(1, int(runs))
        )
        return schedule

    async def pause_schedule(self, schedule_id: str) -> WorkflowSchedule:
        """Stop firing the schedule; a run in flight finishes. Idempotent."""
        record = await self._require_schedule(schedule_id)
        if record.status == SCHEDULE_ENDED:
            raise WorkflowScheduleEndedError(record.schedule_id)
        await self._workflow_store().update_schedule(
            record.schedule_id,
            statuses={SCHEDULE_ACTIVE},
            values={"status": SCHEDULE_PAUSED, "next_fire_at": None},
        )
        return await self.get_schedule(record.schedule_id)

    async def resume_schedule(self, schedule_id: str) -> WorkflowSchedule:
        """Fire the schedule again from its next cron time. Idempotent.

        Cron times missed while paused are skipped. A schedule resumed after
        its ``until`` ends. A run still in flight books the next run when it
        ends.
        """
        record = await self._require_schedule(schedule_id)
        if record.status == SCHEDULE_ENDED:
            raise WorkflowScheduleEndedError(record.schedule_id)
        if record.status == SCHEDULE_ACTIVE:
            return await self.get_schedule(record.schedule_id)
        store = self._workflow_store()
        now = time.time()
        in_flight = bool(record.last_run_id) and record.settled_run_id != record.last_run_id
        due = None if in_flight else next_fire_at(record.cron, now)
        if due is not None and record.until is not None and due > record.until:
            ended = await store.update_schedule(
                record.schedule_id,
                statuses={SCHEDULE_PAUSED},
                values={
                    "status": SCHEDULE_ENDED,
                    "end_reason": END_UNTIL,
                    "next_fire_at": None,
                    "ended_at": now,
                },
            )
            if ended is not None:
                await self._runner.post_schedule_end(ended, None)
        else:
            await store.update_schedule(
                record.schedule_id,
                statuses={SCHEDULE_PAUSED},
                values={"status": SCHEDULE_ACTIVE, "next_fire_at": due, "failures": 0},
            )
            self._runner.wake()
        return await self.get_schedule(record.schedule_id)

    async def edit_schedule(
        self,
        schedule_id: str,
        *,
        cron: str = UNSET,
        until: float | None = UNSET,
        workflow_input: dict[str, Any] = UNSET,
        max_attempts: int = UNSET,
    ) -> WorkflowSchedule:
        """Change an open schedule's cron, until, input or attempts.

        Fields left out keep their values; ``until=None`` removes the end. The
        result must stay within the cron bounds, and an input must pass the
        workflow's input contract. A new input replaces the old one whole and
        drops the output the next run would have started from, so that run
        starts from the new input. A run in flight keeps what it started with.
        An active schedule waiting for its next run is due at the new cron's
        next time; a paused one stays paused.
        """
        if all(v is UNSET for v in (cron, until, workflow_input, max_attempts)):
            raise ValueError("an edit needs cron, until, input or max_attempts")
        store = self._workflow_store()
        for _ in range(3):
            record = await self._require_schedule(schedule_id)
            if record.status == SCHEDULE_ENDED:
                raise WorkflowScheduleEndedError(record.schedule_id)
            now = time.time()
            timing = validate_schedule(
                record.cron if cron is UNSET else cron,
                record.until if until is UNSET else until,
                now=now,
            )
            values: dict[str, Any] = {}
            if timing["cron"] != record.cron:
                values["cron"] = timing["cron"]
            if until is not UNSET and timing["until"] != record.until:
                values["until"] = timing["until"]
            if workflow_input is not UNSET:
                normalized = _normalize_workflow_input(workflow_input)
                self._check_schedule_input(record, normalized)
                values["workflow_input"] = normalized
                values["last_output"] = None
            if max_attempts is not UNSET:
                if isinstance(max_attempts, bool) or not isinstance(max_attempts, int):
                    raise ValueError("max_attempts must be an integer")
                if not 1 <= max_attempts <= MAX_STEP_ATTEMPTS:
                    raise ValueError(f"max_attempts must be between 1 and {MAX_STEP_ATTEMPTS}")
                values["max_attempts"] = max_attempts
            # Waiting for its next run (not paused, no run in flight): due at
            # the new cron's next time.
            due = record.next_fire_at
            if record.status == SCHEDULE_ACTIVE and due is not None and "cron" in values:
                due = next_fire_at(timing["cron"], now)
                values["next_fire_at"] = due
            if due is not None and timing["until"] is not None and due > timing["until"]:
                raise WorkflowScheduleError("the schedule's next run would fall after until")
            if not values:
                return await self.get_schedule(record.schedule_id)
            # Only while nothing moved since the read: a run that fired or a
            # pause meanwhile reads it again.
            updated = await store.update_schedule(
                record.schedule_id,
                statuses={record.status},
                values=values,
                expected={"next_fire_at": record.next_fire_at},
            )
            if updated is not None:
                if "next_fire_at" in values:
                    self._runner.wake()
                return await self.get_schedule(record.schedule_id)
        raise WorkflowScheduleError("the schedule kept changing; try the edit again")

    def _check_schedule_input(
        self, record: WorkflowScheduleRecord, workflow_input: dict[str, Any]
    ) -> None:
        """The input against the registered workflow's model, else the stored schema."""
        try:
            input_model = self._workflow_registry.get(record.workflow_id).input_model
        except KeyError:
            input_model = None
        if input_model is not None:
            try:
                input_model.model_validate(workflow_input)
            except ValidationError as exc:
                raise WorkflowInputValidationError(
                    record.workflow_id,
                    exc.errors(include_url=False, include_context=False),
                ) from exc
            return
        input_schema = (record.definition or {}).get("input_schema")
        if input_schema is not None:
            errors = schema_errors(workflow_input, input_schema)
            if errors:
                raise WorkflowInputValidationError(record.workflow_id, errors)

    async def cancel_schedule(self, schedule_id: str) -> WorkflowSchedule:
        """End the schedule for good and stop its run in flight at the next
        step boundary. An ended schedule is returned as it is."""
        record = await self._require_schedule(schedule_id)
        store = self._workflow_store()
        ended = await store.update_schedule(
            record.schedule_id,
            statuses=SCHEDULE_OPEN,
            values={
                "status": SCHEDULE_ENDED,
                "end_reason": END_CANCELLED,
                "next_fire_at": None,
                "ended_at": time.time(),
            },
        )
        if ended is not None:
            if ended.last_run_id and ended.settled_run_id != ended.last_run_id:
                await self._cancel_run_record(ended.last_run_id)
            await self._runner.post_schedule_end(ended, None)
        return await self.get_schedule(record.schedule_id)

    async def _require_schedule(self, schedule_id: str) -> WorkflowScheduleRecord:
        resolved = str(schedule_id or "").strip()
        if not resolved:
            raise ValueError("schedule_id is required")
        store = self._workflow_store()
        record = await store.get_schedule(resolved) if store is not None else None
        if record is None:
            raise WorkflowNotFoundError(f"workflow schedule '{resolved}' was not found")
        return record

    async def get_run(self, workflow_id: str, run_id: str) -> WorkflowRun:
        """One run with its steps, registered or composed."""
        record = await self._require_run(workflow_id, run_id)
        run = _run_from_record(record)
        steps = await self._workflow_store().get_run_steps(record.run_id)
        run.steps = [_step_to_dict(step) for step in steps]
        run.definition = self._serialize_run_definition(record.definition)
        return run

    async def list_session_runs(self, origin_session_id: str, *, limit: int = 20) -> list[WorkflowRun]:
        """The runs a session started, newest first."""
        store = self._workflow_store()
        if store is None:
            return []
        records = await store.list_session_runs(origin_session_id, limit=max(1, int(limit)))
        return [_run_from_record(record) for record in records]

    async def get_run_by_id(self, run_id: str) -> WorkflowRun:
        """One run by its id alone, without its steps."""
        store = self._workflow_store()
        record = await store.get_run(str(run_id or "").strip()) if store is not None else None
        if record is None:
            raise WorkflowNotFoundError(f"workflow run '{run_id}' was not found")
        return _run_from_record(record)

    async def cancel_run(self, workflow_id: str, run_id: str) -> WorkflowRun:
        """Cancel a run that hasn't ended.

        A queued run ends at once. A run in flight stops at its next step
        boundary. A run that already ended is returned as it is. Cancelling a
        schedule's run leaves the schedule as it is; cancel the schedule to
        stop it.
        """
        record = await self._require_run(workflow_id, run_id)
        await self._cancel_run_record(record.run_id)
        return await self.get_run(record.workflow_id, record.run_id)

    async def _cancel_run_record(self, run_id: str) -> None:
        store = self._workflow_store()
        record = await store.get_run(run_id)
        if record is None or record.status in RUN_TERMINAL:
            return
        if self._runner.request_cancel(record.run_id):
            return
        await store.finish_run(record.run_id, status=RUN_CANCELLED, finished_at=time.time())
        # A run started meanwhile stops at its next step.
        self._runner.request_cancel(record.run_id)
        await self._runner.after_run(record.run_id)

    async def _require_run(self, workflow_id: str, run_id: str) -> WorkflowRunRecord:
        """The run, which must belong to ``workflow_id``; registered or composed."""
        resolved_workflow_id = str(workflow_id or "").strip()
        if not resolved_workflow_id:
            raise ValueError("workflow_id is required")
        resolved_run_id = str(run_id or "").strip()
        if not resolved_run_id:
            raise ValueError("run_id is required")
        store = self._workflow_store()
        record = await store.get_run(resolved_run_id) if store is not None else None
        if record is None or record.workflow_id != resolved_workflow_id:
            raise WorkflowNotFoundError(f"workflow run '{resolved_run_id}' was not found")
        return record

    async def resume_run(self, workflow_id: str, run_id: str) -> WorkflowRun:
        """Continue a one-off run from its completed steps.

        A failed or cancelled run goes back in the queue and reruns from the
        first step that did not complete. A completed run, and any run a
        schedule fired, is rejected: a schedule's next run is its retry. A
        queued or running run is left as it is. See
        :class:`WorkflowResumeNotSupportedError`.
        """
        record = await self._require_run(workflow_id, run_id)
        resolved_workflow_id, resolved_run_id = record.workflow_id, record.run_id
        store = self._workflow_store()
        if record.status == RUN_COMPLETED:
            raise WorkflowResumeNotSupportedError(
                resolved_run_id,
                record.status,
                f"workflow run '{resolved_run_id}' already {record.status}; "
                "start a new run instead",
            )
        if record.schedule_id and record.status in RUN_TERMINAL:
            raise WorkflowResumeNotSupportedError(
                resolved_run_id,
                record.status,
                f"workflow run '{resolved_run_id}' belongs to schedule "
                f"'{record.schedule_id}', whose next run is its retry",
            )
        if record.status in RUN_TERMINAL:
            await store.requeue_run(resolved_run_id)
        await self._runner.start(record)
        return await self.get_run(resolved_workflow_id, resolved_run_id)

    async def list_run_step_events(
        self, workflow_id: str, run_id: str
    ) -> list[dict[str, Any]]:
        """Store-backed step audit trail for one run — visible for code steps."""
        record = await self._require_run(workflow_id, run_id)
        events = await self._workflow_store().list_step_events(record.run_id)
        return [
            {
                "run_id": event.run_id,
                "workflow_id": event.workflow_id,
                "step_id": event.step_id,
                "attempt": event.attempt,
                "event_type": event.event_type,
                "seq": event.seq,
                "at": event.at,
                "payload": event.payload,
            }
            for event in events
        ]

    async def stream_run_events(
        self,
        workflow_id: str,
        run_id: str,
        *,
        keepalive_seconds: float = KEEPALIVE_SECONDS,
    ) -> AsyncIterator[WorkflowStreamEvent]:
        record = await self._require_run(workflow_id, run_id)
        return self._stream_step_run_events(
            record.workflow_id, record.run_id, self._workflow_store(), keepalive_seconds
        )

    async def _stream_step_run_events(
        self,
        workflow_id: str,
        run_id: str,
        store: Any,
        keepalive_seconds: float,
    ) -> AsyncIterator[WorkflowStreamEvent]:
        """Emit the run's step events as they land, then its end.

        The stream reads the run again only when the store says it changed (a
        step event or the run finishing) or after ``keepalive_seconds``, when
        it also sends a keep-alive comment.
        """
        emitted: set[tuple[str, int, str]] = set()
        waiter = store.register_run_waiter(run_id)
        try:
            while True:
                # Cleared before reading, so a change during the read wakes
                # the wait below at once.
                waiter.clear()
                for event in await store.list_step_events(run_id):
                    key = (event.step_id, event.seq, event.event_type)
                    if key in emitted:
                        continue
                    emitted.add(key)
                    yield WorkflowStreamEvent(
                        event=event.event_type,
                        data={
                            "workflow_id": workflow_id,
                            "run_id": run_id,
                            "step_id": event.step_id,
                            "attempt": event.attempt,
                            "seq": event.seq,
                            "at": event.at,
                            "payload": event.payload,
                        },
                    )
                run = await store.get_run(run_id)
                if run is not None and run.status in RUN_TERMINAL:
                    yield WorkflowStreamEvent(
                        event="workflow.completed"
                        if run.status == RUN_COMPLETED
                        else "workflow.error",
                        data={
                            "workflow_id": workflow_id,
                            "run_id": run_id,
                            "status": run.status,
                            "result": run.result,
                            "error": run.error,
                        },
                    )
                    return
                try:
                    await asyncio.wait_for(waiter.wait(), timeout=keepalive_seconds)
                except asyncio.TimeoutError:
                    yield WorkflowStreamEvent(event="", data={}, comment="keep-alive")
        finally:
            store.unregister_run_waiter(run_id, waiter)

    def _require_workflow(self, workflow_id: str) -> WorkflowSpec:
        try:
            return self._workflow_registry.get(workflow_id)
        except KeyError as exc:
            raise WorkflowNotFoundError(
                f"workflow '{workflow_id}' is not registered"
            ) from exc

    @staticmethod
    def _serialize_workflow_summary(
        workflow: WorkflowSpec,
        *,
        latest_run: Any | None,
        history_available: bool,
    ) -> dict[str, Any]:
        metadata = workflow.metadata if isinstance(workflow.metadata, dict) else {}
        display_name = str(metadata.get("display_name") or "").strip()
        description = str(metadata.get("description") or "").strip()
        code_count = sum(1 for step in workflow.steps if step.kind == "code")
        agent_count = sum(1 for step in workflow.steps if step.kind == "agent")
        sandbox_count = sum(1 for step in workflow.steps if step.kind == "sandbox")
        step_preview = []
        for ordinal, step in enumerate(workflow.steps[:4]):
            entry: dict[str, Any] = {
                "ordinal": ordinal,
                "step_id": step.step_id,
                "kind": step.kind,
            }
            if step.kind == "agent":
                entry["agent_id"] = getattr(step, "agent_id", None)
            step_preview.append(entry)
        return {
            "workflow_id": workflow.workflow_id,
            "display_name": display_name or workflow.workflow_id,
            "description": description,
            "mode": "pipeline",
            "step_count": len(workflow.steps),
            "step_kinds": {"code": code_count, "agent": agent_count, "sandbox": sandbox_count},
            "step_preview": step_preview,
            "history_available": history_available,
            "latest_run": _run_record_summary(latest_run),
        }

    def _serialize_run_definition(self, raw: dict[str, Any]) -> dict[str, Any] | None:
        """The steps a run stored, shaped like a registered definition.

        A code step is a reference; its schemas come from the registry while
        the step is still registered.
        """
        try:
            definition = load_definition(raw)
        except DefinitionError:
            return None
        steps: list[dict[str, Any]] = []
        for ordinal, step in enumerate(definition.steps):
            entry: dict[str, Any] = {"ordinal": ordinal, **step.model_dump()}
            if isinstance(step, CodeStepRef):
                code_step = self._registered_code_step(step)
                if code_step is not None:
                    entry.update(
                        input_schema=schema_for(code_step.input),
                        output_schema=schema_for(code_step.output),
                        timeout_s=code_step.timeout_s,
                        agent_ids=list(code_step.agent_ids),
                    )
            steps.append(entry)
        return {
            "workflow_id": definition.workflow_id,
            "input_schema": definition.input_schema,
            "steps": steps,
        }

    def _registered_code_step(self, ref: CodeStepRef) -> Any | None:
        try:
            workflow = self._workflow_registry.get(ref.workflow_id)
        except KeyError:
            return None
        return next(
            (
                step
                for step in workflow.steps
                if step.kind == "code" and step.step_id == ref.step_id
            ),
            None,
        )

    @staticmethod
    def _serialize_workflow_definition(workflow: WorkflowSpec) -> dict[str, Any]:
        steps: list[dict[str, Any]] = []
        for ordinal, step in enumerate(workflow.steps):
            entry: dict[str, Any] = {
                "ordinal": ordinal,
                "step_id": step.step_id,
                "kind": step.kind,
                "input_schema": schema_for(step.input),
                "output_schema": schema_for(step.output),
                "timeout_s": step.timeout_s,
            }
            if step.kind == "code":
                entry["agent_ids"] = list(getattr(step, "agent_ids", ()))
            if step.kind == "agent":
                entry["agent_id"] = getattr(step, "agent_id", None)
                entry["instruction"] = getattr(step, "instruction", None)
                entry["skill_name"] = getattr(step, "skill_name", None)
            if step.kind == "sandbox":
                entry["code"] = getattr(step, "code", None)
            steps.append(entry)
        return {
            "workflow_id": workflow.workflow_id,
            "mode": "pipeline",
            "metadata": dict(workflow.metadata),
            "input_schema": schema_for(workflow.input_model),
            "steps": steps,
        }


# A composed workflow's id goes into its run ids, which are colon-delimited.
_COMPOSED_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


def _composed_workflow_id(workflow_id: str) -> str:
    resolved = str(workflow_id or "").strip()
    if not _COMPOSED_ID.match(resolved):
        raise WorkflowDefinitionError(
            resolved or "composed",
            "a composed workflow id is 1-64 lowercase letters, digits or '-'",
        )
    return resolved


def _normalize_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip()
    return text or None


def _normalize_workflow_input(value: dict[str, Any] | None) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("workflow_input must be a JSON object")
    return dict(value)


def _run_record_summary(record: Any | None) -> dict[str, Any] | None:
    if record is None:
        return None
    return {
        "run_id": record.run_id,
        "status": record.status,
        "created_at": float(record.created_at or 0.0),
        "started_at": record.started_at,
        "finished_at": record.finished_at,
    }


def _run_from_record(record: Any) -> WorkflowRun:
    """Map a WorkflowStore run record to the public WorkflowRun projection."""
    return WorkflowRun(
        run_id=record.run_id,
        workflow_id=record.workflow_id,
        dedup_key=record.dedup_key,
        status=record.status,
        created_at=float(record.created_at or 0.0),
        started_at=record.started_at,
        finished_at=record.finished_at,
        error=record.error,
        workflow_input=dict(record.workflow_input),
        origin_session_id=record.origin_session_id,
        app_id=record.app_id,
        policy_id=record.policy_id,
        result=record.result,
        schedule_id=record.schedule_id,
        max_attempts=record.max_attempts,
    )


def _schedule_from_record(record: WorkflowScheduleRecord) -> WorkflowSchedule:
    """Map a WorkflowStore schedule record to the public WorkflowSchedule."""
    return WorkflowSchedule(
        schedule_id=record.schedule_id,
        workflow_id=record.workflow_id,
        cron=record.cron,
        status=record.status,
        created_at=float(record.created_at or 0.0),
        until=record.until,
        end_reason=record.end_reason,
        next_fire_at=record.next_fire_at,
        fires=record.fires,
        failures=record.failures,
        last_run_id=record.last_run_id,
        last_output=record.last_output,
        workflow_input=dict(record.workflow_input or {}),
        max_attempts=record.max_attempts,
        dedup_key=record.dedup_key,
        origin_session_id=record.origin_session_id,
        app_id=record.app_id,
        policy_id=record.policy_id,
        ended_at=record.ended_at,
    )


def _step_to_dict(step: Any) -> dict[str, Any]:
    return {
        "step_id": step.step_id,
        "ordinal": step.ordinal,
        "kind": step.kind,
        "status": step.status,
        "input_snapshot": step.input_snapshot,
        "output_snapshot": step.output_snapshot,
        "error": step.error,
        "attempt": step.attempt,
        "agent_request_id": step.agent_request_id,
        "started_at": step.started_at,
        "finished_at": step.finished_at,
    }


def _parse_time_filter(value: str | None) -> float | None:
    normalized = _normalize_optional_text(value)
    if normalized is None:
        return None
    try:
        return float(normalized)
    except ValueError:
        pass
    text = normalized
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.timestamp()

