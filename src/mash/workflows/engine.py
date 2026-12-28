"""Forward-pipeline workflow engine.

Runs the steps of the definition stored on a run, once: step *n*'s output
threads into step *n+1*'s input (merged over the immutable
``workflow_input``), coerced and validated at each boundary, through a code
step's pydantic models or an agent step's stored JSON schemas. A run a
schedule fired also starts from the previous run's last output (its
``carry``). The registry is read only to look up the Python code steps the
definition references.

A step that fails is tried again up to the run's ``max_attempts``; then the
run fails. Cancelling a run stops it at the next step boundary.

A run's durable state is its rows in the workflow store. Each step records its
input and output in ``workflow_steps``, so a run that stopped (a host crash, a
failed step that was resumed) continues from them: a ``completed`` step is
skipped and its stored output feeds the next step. A step that did not
complete runs again under a new attempt, unless it was running when the host
died, in which case it keeps its attempt and an agent step reattaches to the
request it started.

``WorkflowRunner`` runs each run as a task on the host, at most
``MAX_CONCURRENT_RUNS`` at a time. It continues the deployment's unfinished
runs when the host starts, fires each active schedule's next run when it is
due, and settles a schedule when its run ends: it saves the output, counts
failures, decides whether the schedule ends, pauses or runs next, and posts
the report to the schedule's session.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from mash.runtime.structured_output import serialize_structured_output

from .agents import collect_terminal_payload, post_inline_agent_request
from .definition import (
    AgentRunStep,
    DefinitionError,
    RunStep,
    SandboxRunStep,
    coerce_to_schema,
    load_definition,
    resolve_steps,
)
from .runs import (
    run_session_id,
    runner_run_id_prefix,
    runner_schedule_id_prefix,
    schedule_run_id,
)
from .sandbox_steps import run_sandbox_step
from .schedule import next_fire_at
from .spec import CodeStep, StepContext
from .store import (
    END_DONE,
    END_FAILED,
    END_UNTIL,
    RUN_CANCELLED,
    RUN_COMPLETED,
    RUN_FAILED,
    RUN_QUEUED,
    RUN_TERMINAL,
    SCHEDULE_ACTIVE,
    SCHEDULE_ENDED,
    SCHEDULE_OPEN,
    SCHEDULE_PAUSED,
    STEP_COMPLETED,
    STEP_EVENT_COMPLETED,
    STEP_EVENT_FAILED,
    STEP_EVENT_STARTED,
    STEP_FAILED,
    STEP_RUNNING,
    WorkflowRunRecord,
    WorkflowScheduleRecord,
    WorkflowStepRecord,
    WorkflowStore,
)

if TYPE_CHECKING:
    from mash.runtime.host.host import Host

logger = logging.getLogger(__name__)

# Running runs per host.
MAX_CONCURRENT_RUNS = 8
# A run continued this many times after a crash without finishing fails.
MAX_RECOVERIES = 10
# A schedule whose runs fail this many times in a row pauses.
MAX_FAILURES_IN_A_ROW = 3
# The scheduler looks for due schedules at least this often.
SCHEDULER_MAX_SLEEP_SECONDS = 60.0
# The last output quoted in an event's message, at most.
EXIT_OUTPUT_CHARS = 2000


class RunCancelled(Exception):
    """The run was cancelled; raised at a step boundary."""


@dataclass(frozen=True)
class WorkflowExecutionContext:
    """Inputs the engine needs to execute one workflow run.

    ``steps`` come from the definition stored on the run. ``carry`` is the
    previous run's last output, for a run a schedule fired, merged into the
    first step's input.
    """

    host: "Host"
    workflow_id: str
    steps: list[RunStep]
    run_id: str
    workflow_input: dict[str, Any]
    app_id: str | None = None
    policy_id: str | None = None
    policy: dict[str, Any] | None = None
    origin_session_id: str | None = None
    max_attempts: int = 1
    carry: dict[str, Any] | None = None
    cancelled: asyncio.Event = field(default_factory=asyncio.Event, compare=False)


def _store(host: "Host") -> WorkflowStore:
    store = getattr(host, "get_workflow_store", lambda: None)()
    if store is None:
        raise RuntimeError("workflow store is not available on this host")
    return store


async def _with_timeout(awaitable: Any, timeout_s: float | None, step_id: str) -> Any:
    if timeout_s is None:
        return await awaitable
    try:
        return await asyncio.wait_for(awaitable, timeout=timeout_s)
    except asyncio.TimeoutError as exc:
        raise RuntimeError(
            f"workflow step '{step_id}' exceeded its {timeout_s}s timeout"
        ) from exc


async def _run_in_daemon_thread(fn: Any, *args: Any) -> Any:
    """Run a sync step body in a thread of its own, off the host's loop.

    A thread can't be stopped, so when the step's timeout passes the step
    fails and the body keeps running until it returns. The thread is a daemon,
    so a body that never returns doesn't hold up host shutdown. The body sees
    the caller's context variables.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[Any] = loop.create_future()
    context = contextvars.copy_context()

    def _settle(outcome: Any, error: BaseException | None) -> None:
        if future.done():
            return
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(outcome)

    def _target() -> None:
        try:
            outcome = context.run(fn, *args)
        except BaseException as exc:  # reported to the awaiting step
            error: BaseException | None = exc
            outcome = None
        else:
            error = None
        try:
            loop.call_soon_threadsafe(_settle, outcome, error)
        except RuntimeError:  # the loop closed while the body ran
            pass

    threading.Thread(target=_target, name="mash-code-step", daemon=True).start()
    return await future


async def _record_step(
    store: WorkflowStore,
    *,
    run_id: str,
    workflow_id: str,
    step: RunStep,
    ordinal: int,
    attempt: int,
    status: str,
    input_snapshot: dict[str, Any] | None,
    output_snapshot: dict[str, Any] | None,
    error: str | None,
    agent_request_id: str | None,
    event_type: str,
    event_payload: dict[str, Any] | None,
) -> None:
    now = time.time()
    await store.upsert_step(
        WorkflowStepRecord(
            run_id=run_id,
            workflow_id=workflow_id,
            step_id=step.step_id,
            ordinal=ordinal,
            kind=step.kind,
            status=status,
            input_snapshot=input_snapshot,
            output_snapshot=output_snapshot,
            error=error,
            attempt=attempt,
            agent_request_id=agent_request_id,
            started_at=now if status == STEP_RUNNING else None,
            finished_at=now if status in (STEP_COMPLETED, STEP_FAILED) else None,
        )
    )
    await store.append_step_event(
        run_id=run_id,
        workflow_id=workflow_id,
        step_id=step.step_id,
        event_type=event_type,
        at=now,
        attempt=attempt,
        payload=event_payload,
    )


async def _run_code_step(
    ctx: WorkflowExecutionContext,
    step: CodeStep,
    input_snapshot: dict[str, Any],
    attempt: int,
) -> dict[str, Any]:
    inp = step.input.model_validate(input_snapshot)
    step_ctx = StepContext(
        run_id=ctx.run_id,
        step_id=step.step_id,
        workflow_input=dict(ctx.workflow_input),
        attempt=attempt,
        app_id=ctx.app_id,
        policy_id=ctx.policy_id,
        policy=dict(ctx.policy) if ctx.policy is not None else None,
        origin_session_id=ctx.origin_session_id,
        browsers=getattr(ctx.host, "get_browsers", lambda: None)(),
    )

    if inspect.iscoroutinefunction(step.run):
        invocation = step.run(inp, step_ctx)
    else:
        invocation = _run_in_daemon_thread(step.run, inp, step_ctx)
    out = await _with_timeout(invocation, step.timeout_s, step.step_id)
    if not isinstance(out, step.output):
        out = step.output.model_validate(out)
    return out.model_dump(mode="json")


def _coerce_input(step: RunStep, merged: dict[str, Any]) -> dict[str, Any]:
    """Build the step's input snapshot.

    A code step's pydantic ``input`` model coerces and validates the merged
    dict. An agent or sandbox step's stored input schema does the same;
    without one the merged dict passes through unchanged.
    """
    if isinstance(step, CodeStep):
        return step.input.model_validate(merged).model_dump(mode="json")
    if step.input_schema is None:
        return dict(merged)
    return coerce_to_schema(
        merged, step.input_schema, label=f"workflow step '{step.step_id}' input"
    )


def _extract_agent_output(step: AgentRunStep, payload: dict[str, Any]) -> dict[str, Any]:
    response = payload.get("response")
    if not isinstance(response, dict):
        raise RuntimeError(
            f"workflow step '{step.step_id}' completed without a response payload"
        )
    structured = response.get("structured_output")
    if not isinstance(structured, dict):
        raise RuntimeError(
            f"workflow step '{step.step_id}' response structured_output is required"
        )
    return coerce_to_schema(
        structured, step.output_schema, label=f"workflow step '{step.step_id}' output"
    )


def _agent_step_message(
    step: AgentRunStep,
    *,
    workflow_id: str,
    run_id: str,
    workflow_input: dict[str, Any],
    input_snapshot: dict[str, Any],
) -> str:
    """Envelope sent to an agent step.

    ``input`` is the coerced step input (``workflow_input`` merged with the prior
    step's output, or for a scheduled run's first step the previous run's last
    output).
    A ``skill_name`` adds the load-this-skill-first instructions.
    """
    payload: dict[str, Any] = {
        "workflow_id": workflow_id,
        "workflow_run_id": run_id,
        "step_id": step.step_id,
        "workflow_input": dict(workflow_input),
        "input": dict(input_snapshot),
    }
    if step.instruction:
        payload["instruction"] = step.instruction
    skill_name = step.skill_name
    if skill_name:
        payload["skill_name"] = skill_name
        payload["workflow_task_instructions"] = [
            f'Your first action must be calling the Skill tool with arguments {{"name": "{skill_name}"}}.',
            "After the Skill tool returns, follow the loaded skill instructions.",
            "Execute only the step identified by step_id.",
        ]
    return json.dumps(payload, ensure_ascii=True)


def _step_attempt(existing: WorkflowStepRecord | None) -> int:
    """1 for a new step; the same attempt for one the host died in; else the next."""
    if existing is None:
        return 1
    if existing.status == STEP_RUNNING:
        return max(1, int(existing.attempt))
    return max(1, int(existing.attempt)) + 1


class ForwardPipelineStrategy:
    """The one shape every workflow runs: a linear forward pipeline."""

    async def run(self, ctx: WorkflowExecutionContext) -> dict[str, Any] | None:
        """Run the steps and end the run; None when the run had already ended."""
        store = _store(ctx.host)
        run_id = ctx.run_id
        if not await store.mark_run_started(run_id, time.time()):
            return None
        try:
            result = await self._run_steps(ctx, store)
        except RunCancelled:
            await store.finish_run(run_id, status=RUN_CANCELLED, finished_at=time.time())
            return _outcome(ctx, RUN_CANCELLED, ctx.carry or {})
        status = RUN_CANCELLED if ctx.cancelled.is_set() else RUN_COMPLETED
        await store.finish_run(run_id, status=status, result=result, finished_at=time.time())
        return _outcome(ctx, status, result)

    async def _run_steps(
        self, ctx: WorkflowExecutionContext, store: WorkflowStore
    ) -> dict[str, Any]:
        recorded = {step.step_id: step for step in await store.get_run_steps(ctx.run_id)}
        prev_output: dict[str, Any] | None = ctx.carry
        result: dict[str, Any] = {}
        for ordinal, step in enumerate(ctx.steps):
            existing = recorded.get(step.step_id)
            if existing is not None and existing.status == STEP_COMPLETED:
                prev_output = dict(existing.output_snapshot or {})
                result = prev_output
                continue
            attempt = _step_attempt(existing)
            tries = 0
            while True:
                if ctx.cancelled.is_set():
                    raise RunCancelled()
                tries += 1
                try:
                    output = await self._run_step(
                        ctx, store, step, ordinal, attempt, prev_output
                    )
                    break
                except Exception as exc:
                    if tries < max(1, ctx.max_attempts):
                        attempt += 1
                        continue
                    await store.finish_run(
                        ctx.run_id, status=RUN_FAILED, error=str(exc), finished_at=time.time()
                    )
                    raise
            prev_output = output
            result = output
        return result

    async def _run_step(
        self,
        ctx: WorkflowExecutionContext,
        store: WorkflowStore,
        step: RunStep,
        ordinal: int,
        attempt: int,
        prev_output: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """One attempt at one step, recorded; raises when the attempt fails."""
        run_id = ctx.run_id
        wf_id = ctx.workflow_id
        merged = {**ctx.workflow_input, **(prev_output or {})}
        input_snapshot: dict[str, Any] = merged
        # The failure path records this, so a step that fails in _coerce_input
        # must not carry another attempt's request id into its row.
        agent_request_id: str | None = None
        record = {
            "run_id": run_id,
            "workflow_id": wf_id,
            "step": step,
            "ordinal": ordinal,
            "attempt": attempt,
        }
        try:
            input_snapshot = _coerce_input(step, merged)
            if isinstance(step, AgentRunStep):
                agent_request_id = await post_inline_agent_request(
                    ctx.host,
                    agent_id=step.agent_id,
                    message=_agent_step_message(
                        step,
                        workflow_id=wf_id,
                        run_id=run_id,
                        workflow_input=ctx.workflow_input,
                        input_snapshot=input_snapshot,
                    ),
                    structured_output=serialize_structured_output(step.output_schema),
                    workflow_id=wf_id,
                    workflow_run_id=run_id,
                    task_id=step.step_id,
                    # Never the origin session: runs don't write to its board.
                    session_id=run_session_id(run_id),
                    app_id=ctx.app_id,  # type: ignore[arg-type]
                    policy_id=ctx.policy_id,  # type: ignore[arg-type]
                    policy=ctx.policy,  # type: ignore[arg-type]
                    attempt=attempt,
                )

            await _record_step(
                store,
                **record,
                status=STEP_RUNNING,
                input_snapshot=input_snapshot,
                output_snapshot=None,
                error=None,
                agent_request_id=agent_request_id,
                event_type=STEP_EVENT_STARTED,
                event_payload=None,
            )

            if isinstance(step, CodeStep):
                output_snapshot = await _run_code_step(ctx, step, input_snapshot, attempt)
            elif isinstance(step, SandboxRunStep):
                raw = await run_sandbox_step(
                    ctx.host,
                    step,
                    run_id=run_id,
                    ordinal=ordinal,
                    attempt=attempt,
                    policy_id=ctx.policy_id,
                    policy=ctx.policy,
                    input_snapshot=input_snapshot,
                )
                output_snapshot = coerce_to_schema(
                    raw, step.output_schema, label=f"workflow step '{step.step_id}' output"
                )
            else:
                payload = await _with_timeout(
                    collect_terminal_payload(
                        ctx.host, step.agent_id, agent_request_id  # type: ignore[arg-type]
                    ),
                    step.timeout_s,
                    step.step_id,
                )
                output_snapshot = _extract_agent_output(step, payload)
        except Exception as exc:
            error = str(exc)
            await _record_step(
                store,
                **record,
                status=STEP_FAILED,
                input_snapshot=input_snapshot,
                output_snapshot=None,
                error=error,
                agent_request_id=agent_request_id,
                event_type=STEP_EVENT_FAILED,
                event_payload={"error": error},
            )
            raise

        await _record_step(
            store,
            **record,
            status=STEP_COMPLETED,
            input_snapshot=input_snapshot,
            output_snapshot=output_snapshot,
            error=None,
            agent_request_id=agent_request_id,
            event_type=STEP_EVENT_COMPLETED,
            event_payload=None,
        )
        return output_snapshot


def _outcome(ctx: WorkflowExecutionContext, status: str, result: dict[str, Any]) -> dict[str, Any]:
    return {
        "workflow_id": ctx.workflow_id,
        "run_id": ctx.run_id,
        "status": status,
        "result": result,
        "completed_at": time.time(),
    }


FORWARD_PIPELINE_STRATEGY = ForwardPipelineStrategy()


class WorkflowRunner:
    """Runs a host's workflow runs as tasks, fires due schedules, settles them."""

    def __init__(self, host: "Host", *, runner_id: str) -> None:
        self._host = host
        self._runner_id = runner_id
        self._slots = asyncio.Semaphore(MAX_CONCURRENT_RUNS)
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._cancels: dict[str, asyncio.Event] = {}
        self._wake = asyncio.Event()
        self._scheduler: asyncio.Task[None] | None = None

    def is_running(self, run_id: str) -> bool:
        return run_id in self._tasks

    def request_cancel(self, run_id: str) -> bool:
        """Stop a run in flight at its next step boundary; False if none runs."""
        cancelled = self._cancels.get(run_id)
        if cancelled is None:
            return False
        cancelled.set()
        return True

    def wake(self) -> None:
        """Have the scheduler look for due schedules now."""
        self._wake.set()

    async def start(self, run: WorkflowRunRecord) -> None:
        """Run ``run``, unless it already runs.

        The steps come from the definition stored on the run. A run whose
        definition can't be executed (a referenced code step is no longer
        registered) fails instead.
        """
        if run.run_id in self._tasks:
            return
        try:
            steps = resolve_steps(
                load_definition(run.definition), self._host.get_workflow_registry()
            )
        except DefinitionError as exc:
            await _store(self._host).finish_run(
                run.run_id, status=RUN_FAILED, error=str(exc), finished_at=time.time()
            )
            await self.after_run(run.run_id)
            return
        cancelled = asyncio.Event()
        ctx = WorkflowExecutionContext(
            host=self._host,
            workflow_id=run.workflow_id,
            steps=steps,
            run_id=run.run_id,
            workflow_input=dict(run.workflow_input or {}),
            app_id=run.app_id,
            policy_id=run.policy_id,
            policy=run.policy,
            origin_session_id=run.origin_session_id,
            max_attempts=run.max_attempts,
            carry=dict(run.carry) if run.carry else None,
            cancelled=cancelled,
        )
        task = asyncio.create_task(self._run(ctx), name=f"mash-workflow-{run.run_id}")
        self._tasks[run.run_id] = task
        self._cancels[run.run_id] = cancelled

        def _forget(_: Any) -> None:
            self._tasks.pop(run.run_id, None)
            self._cancels.pop(run.run_id, None)
            self._wake.set()

        task.add_done_callback(_forget)

    async def recover(self) -> None:
        """Continue this runner's unfinished runs, settle the schedules whose
        last run ended unsettled, and start the scheduler."""
        store = _store(self._host)
        for run in await store.list_unfinished_runs(runner_run_id_prefix(self._runner_id)):
            if run.run_id in self._tasks:
                continue
            if await store.count_recovery(run.run_id) > MAX_RECOVERIES:
                await store.finish_run(
                    run.run_id,
                    status=RUN_FAILED,
                    error=(
                        f"the run did not finish after {MAX_RECOVERIES} recoveries; "
                        "start a new run"
                    ),
                    finished_at=time.time(),
                )
                await self.after_run(run.run_id)
                continue
            await self.start(run)
        for schedule in await store.list_unsettled_schedules(
            runner_schedule_id_prefix(self._runner_id)
        ):
            if schedule.last_run_id:
                await self.settle(schedule.last_run_id)
        if self._scheduler is None:
            self._scheduler = asyncio.create_task(
                self._schedule(), name=f"mash-workflow-scheduler-{self._runner_id}"
            )

    async def start_due(self) -> None:
        """Fire every active schedule whose next run is due."""
        store = _store(self._host)
        now = time.time()
        for schedule in await store.list_due_schedules(
            runner_schedule_id_prefix(self._runner_id), now
        ):
            await self.fire(schedule.schedule_id, now=now)

    async def fire(self, schedule_id: str, *, now: float) -> WorkflowRunRecord | None:
        """Start the schedule's next run if it is due; None when it isn't.

        The run reads the schedule's policy now. A schedule whose policy no
        longer exists ends as failed.
        """
        store = _store(self._host)
        schedule = await store.get_schedule(schedule_id)
        if schedule is None:
            return None
        policy: dict[str, Any] | None = None
        if schedule.policy_id is not None:
            from mash.policies.models import PolicyNotFoundError

            try:
                policy = await self._host.read_policy(schedule.policy_id)
            except PolicyNotFoundError:
                ended = await store.update_schedule(
                    schedule_id,
                    statuses=SCHEDULE_OPEN,
                    values={
                        "status": SCHEDULE_ENDED,
                        "end_reason": END_FAILED,
                        "next_fire_at": None,
                        "ended_at": now,
                    },
                )
                if ended is not None:
                    await self.post_schedule_end(
                        ended, None, error=f"policy '{schedule.policy_id}' no longer exists"
                    )
                return None

        def _make_run(locked: WorkflowScheduleRecord) -> WorkflowRunRecord:
            return WorkflowRunRecord(
                run_id=schedule_run_id(locked.schedule_id, locked.fires + 1),
                workflow_id=locked.workflow_id,
                status=RUN_QUEUED,
                workflow_input=dict(locked.workflow_input or {}),
                definition=dict(locked.definition or {}),
                schedule_id=locked.schedule_id,
                carry=dict(locked.last_output) if locked.last_output else None,
                max_attempts=locked.max_attempts,
                origin_session_id=locked.origin_session_id,
                app_id=locked.app_id,
                policy_id=locked.policy_id,
                policy=policy,
                created_at=now,
            )

        run = await store.fire_schedule(schedule_id, now=now, make_run=_make_run)
        if run is not None:
            await self.start(run)
        return run

    async def _schedule(self) -> None:
        store = _store(self._host)
        prefix = runner_schedule_id_prefix(self._runner_id)
        while True:
            self._wake.clear()
            timeout = SCHEDULER_MAX_SLEEP_SECONDS
            try:
                await self.start_due()
                due = await store.next_fire_due_at(prefix)
                if due is not None:
                    timeout = max(0.0, min(due - time.time(), SCHEDULER_MAX_SLEEP_SECONDS))
            except Exception:
                logger.warning("workflow scheduler pass failed", exc_info=True)
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass

    async def close(self) -> None:
        if self._scheduler is not None:
            self._scheduler.cancel()
            await asyncio.gather(self._scheduler, return_exceptions=True)
            self._scheduler = None
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        # A cancelled run stays running in the store; the next start continues it.
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._cancels.clear()

    async def _run(self, ctx: WorkflowExecutionContext) -> None:
        async with self._slots:
            try:
                await FORWARD_PIPELINE_STRATEGY.run(ctx)
            except Exception:
                # The pipeline recorded the failure on the run.
                logger.info("workflow run %s failed", ctx.run_id, exc_info=True)
        await self.after_run(ctx.run_id)

    async def after_run(self, run_id: str) -> None:
        """Settle the schedule of a run that ended, or post a one-off run's exit."""
        try:
            run = await _store(self._host).get_run(run_id)
        except Exception:
            logger.warning("reading ended run %s failed", run_id, exc_info=True)
            return
        if run is None or run.status not in RUN_TERMINAL:
            return
        if run.schedule_id:
            await self.settle(run_id)
        else:
            await self.post_exit(run_id)

    async def settle(self, run_id: str) -> None:
        """Take a scheduled run's end into its schedule, once.

        Saves a completed run's output for the next run, counts failures in a
        row, and decides what the schedule does next: ``done: true`` ends it,
        ``MAX_FAILURES_IN_A_ROW`` failures pause it, a next cron time past
        ``until`` ends it, and otherwise an active schedule books its next
        run. Then it posts the report: the schedule's end, or the run's exit
        when its last step said ``notify: true`` or it failed.
        """
        store = _store(self._host)
        for _ in range(3):
            run = await store.get_run(run_id)
            if run is None or not run.schedule_id or run.status not in RUN_TERMINAL:
                return
            schedule = await store.get_schedule(run.schedule_id)
            if (
                schedule is None
                or schedule.status not in SCHEDULE_OPEN
                or schedule.last_run_id != run.run_id
                or schedule.settled_run_id == run.run_id
            ):
                return
            now = time.time()
            output = dict(run.result or {}) if run.status == RUN_COMPLETED else {}
            failures = schedule.failures + 1 if run.status == RUN_FAILED else 0
            values: dict[str, Any] = {"settled_run_id": run.run_id, "failures": failures}
            if run.status == RUN_COMPLETED:
                values["last_output"] = output
            end_reason: str | None = None
            next_at: float | None = None
            status = schedule.status
            if output.get("done") is True:
                end_reason = END_DONE
            elif run.status == RUN_FAILED and failures >= MAX_FAILURES_IN_A_ROW:
                status = SCHEDULE_PAUSED
            elif status == SCHEDULE_ACTIVE:
                next_at = next_fire_at(schedule.cron, now)
                if schedule.until is not None and next_at > schedule.until:
                    end_reason, next_at = END_UNTIL, None
            if end_reason is not None:
                values.update(
                    status=SCHEDULE_ENDED, end_reason=end_reason, next_fire_at=None, ended_at=now
                )
            else:
                values.update(status=status, next_fire_at=next_at)
            updated = await store.update_schedule(
                schedule.schedule_id,
                statuses={schedule.status},
                values=values,
                unsettled_run_id=run.run_id,
            )
            if updated is None:
                # Paused, resumed or cancelled meanwhile: read it again.
                continue
            if updated.status == SCHEDULE_ENDED:
                await self.post_schedule_end(updated, run)
            elif run.status == RUN_FAILED or output.get("notify") is True:
                await self._post_run_event(run, updated)
            if next_at is not None:
                self._wake.set()
            return

    async def post_exit(self, run_id: str) -> None:
        """Post an ended one-off run's exit event to the session that started it.

        The event id is ``run:<run_id>:exit``, so posting it again is a no-op.
        A run that hasn't ended, has no origin session, or names no app or
        policy posts nothing. A failed post is logged; the run stays ended.
        """
        try:
            run = await _store(self._host).get_run(run_id)
        except Exception:
            logger.warning("reading run %s failed", run_id, exc_info=True)
            return
        if run is None or run.status not in RUN_TERMINAL:
            return
        await self._post_run_event(run, None)

    async def _post_run_event(
        self, run: WorkflowRunRecord, schedule: WorkflowScheduleRecord | None
    ) -> None:
        metadata: dict[str, Any] = _run_metadata(run)
        if schedule is not None:
            metadata["schedule"] = schedule_metadata(schedule)
        await self._post(
            session_id=run.origin_session_id,
            app_id=run.app_id,
            policy_id=run.policy_id,
            event_id=f"run:{run.run_id}:exit",
            message=exit_message(run, schedule),
            metadata=metadata,
        )

    async def post_schedule_end(
        self,
        schedule: WorkflowScheduleRecord,
        run: WorkflowRunRecord | None,
        *,
        error: str | None = None,
    ) -> None:
        """Post ``schedule:<schedule_id>:end`` to the schedule's session, with
        the run that ended it, if any."""
        metadata: dict[str, Any] = {
            "workflow_id": schedule.workflow_id,
            "schedule": schedule_metadata(schedule),
        }
        if run is not None:
            metadata.update(_run_metadata(run))
        if error is not None:
            metadata["error"] = error
        await self._post(
            session_id=schedule.origin_session_id,
            app_id=schedule.app_id,
            policy_id=schedule.policy_id,
            event_id=f"schedule:{schedule.schedule_id}:end",
            message=schedule_end_message(schedule, run, error=error),
            metadata=metadata,
        )

    async def _post(
        self,
        *,
        session_id: str | None,
        app_id: str | None,
        policy_id: str | None,
        event_id: str,
        message: str,
        metadata: dict[str, Any],
    ) -> None:
        """Post one workflow event; nothing without a session, app and policy."""
        events = getattr(self._host, "get_event_service", lambda: None)()
        if not session_id or not app_id or not policy_id or events is None:
            return
        try:
            from mash.runtime.requests import SOURCE_WORKFLOW
            from mash.sessions.service import NewEvent

            await events.post_event(
                session_id,
                NewEvent(
                    event_id=event_id,
                    app_id=app_id,
                    policy_id=policy_id,
                    message=message,
                    metadata=metadata,
                    source=SOURCE_WORKFLOW,
                ),
            )
        except Exception:
            logger.warning("posting workflow event %s failed", event_id, exc_info=True)


def _run_metadata(run: WorkflowRunRecord) -> dict[str, Any]:
    """The run as it ended: what the companion reports from."""
    return {
        "run_id": run.run_id,
        "workflow_id": run.workflow_id,
        "status": run.status,
        "error": run.error,
        "input": run.workflow_input,
        "output": run.result,
    }


def schedule_metadata(schedule: WorkflowScheduleRecord) -> dict[str, Any]:
    return {
        "schedule_id": schedule.schedule_id,
        "cron": schedule.cron,
        "until": schedule.until,
        "status": schedule.status,
        "end_reason": schedule.end_reason,
        "next_fire_at": schedule.next_fire_at,
        "fires": schedule.fires,
        "failures": schedule.failures,
    }


def _output_text(result: dict[str, Any] | None) -> str:
    output = json.dumps(result or {}, ensure_ascii=False, sort_keys=True)
    if len(output) > EXIT_OUTPUT_CHARS:
        output = output[: EXIT_OUTPUT_CHARS - 1] + "…"
    return output


def utc_text(epoch: float) -> str:
    """Epoch seconds as ``YYYY-MM-DD HH:MM UTC``."""
    from datetime import datetime, timezone

    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def exit_message(
    run: WorkflowRunRecord, schedule: WorkflowScheduleRecord | None = None
) -> str:
    """One line: the workflow, how the run ended, what's next and the output."""
    detail = f" Error: {run.error}." if run.error else ""
    line = f"Workflow '{run.workflow_id}' run {run.run_id} ended: {run.status}.{detail}"
    if schedule is not None:
        if schedule.status == SCHEDULE_PAUSED and schedule.failures >= MAX_FAILURES_IN_A_ROW:
            line += (
                f" Schedule {schedule.schedule_id} paused after "
                f"{schedule.failures} failed runs in a row."
            )
        elif schedule.next_fire_at is not None:
            line += f" Next run {utc_text(schedule.next_fire_at)}."
    return f"{line} Output: {_output_text(run.result)}"


def schedule_end_message(
    schedule: WorkflowScheduleRecord,
    run: WorkflowRunRecord | None,
    *,
    error: str | None = None,
) -> str:
    """One line: the schedule, why it ended, and the run that ended it."""
    line = (
        f"Workflow '{schedule.workflow_id}' schedule {schedule.schedule_id} ended: "
        f"{schedule.end_reason or schedule.status}."
    )
    if error:
        line += f" Error: {error}."
    if run is not None:
        detail = f" Error: {run.error}." if run.error else ""
        line += (
            f" Last run {run.run_id}: {run.status}.{detail}"
            f" Output: {_output_text(run.result)}"
        )
    return line


__all__ = [
    "FORWARD_PIPELINE_STRATEGY",
    "ForwardPipelineStrategy",
    "MAX_CONCURRENT_RUNS",
    "MAX_FAILURES_IN_A_ROW",
    "RunCancelled",
    "WorkflowExecutionContext",
    "WorkflowRunner",
]
