"""Forward-pipeline workflow engine.

Runs the steps of the definition stored on a run, one tick at a time: step
*n*'s output threads into step *n+1*'s input (merged over the immutable
``workflow_input``), coerced and validated at each boundary, through a code
step's pydantic models or an agent step's stored JSON schemas. A tick's first
step also sees the previous tick's last output. The registry is read only to
look up the Python code steps the definition references.

A tick ends the run when the run has no schedule or the last step's output
says ``done``; otherwise the run waits for its next tick, or expires when the
next one would fall past its ``expires_at``. A step that fails is tried again
up to the run's ``max_attempts``; then the tick fails and so does the run.
Cancelling a run stops it at the next step boundary.

A run's durable state is its rows in the workflow store. Each step records its
input and output in ``workflow_steps`` per tick, so a tick that stopped (a host
crash, a failed step that was resumed) continues from them: a ``completed``
step is skipped and its stored output feeds the next step. A step that did not
complete runs again under a new attempt, unless it was running when the host
died, in which case it keeps its attempt and an agent step reattaches to the
request it started.

``WorkflowRunner`` runs each tick as a task on the host, at most
``MAX_CONCURRENT_RUNS`` at a time; a waiting run holds no slot. It continues
the deployment's unfinished runs when the host starts and starts each waiting
run's tick when it is due.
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
from .runs import run_session_id, runner_run_id_prefix
from .sandbox_steps import run_sandbox_step
from .spec import CodeStep, StepContext
from .store import (
    RUN_TERMINAL,
    RUN_CANCELLED,
    RUN_COMPLETED,
    RUN_EXPIRED,
    RUN_FAILED,
    STEP_COMPLETED,
    STEP_EVENT_COMPLETED,
    STEP_EVENT_FAILED,
    STEP_EVENT_STARTED,
    STEP_FAILED,
    STEP_RUNNING,
    WorkflowRunRecord,
    WorkflowStepRecord,
    WorkflowStore,
)

if TYPE_CHECKING:
    from mash.runtime.host.host import Host

logger = logging.getLogger(__name__)

# Running ticks per host; a waiting run holds no slot.
MAX_CONCURRENT_RUNS = 8
# A run continued this many times after a crash without finishing fails.
MAX_RECOVERIES = 10
# The scheduler looks for due ticks at least this often.
SCHEDULER_MAX_SLEEP_SECONDS = 60.0
# The last output quoted in an exit event's message, at most.
EXIT_OUTPUT_CHARS = 2000


class RunCancelled(Exception):
    """The run was cancelled; raised at a step boundary."""


@dataclass(frozen=True)
class WorkflowExecutionContext:
    """Inputs the engine needs to execute one tick of a workflow run.

    ``steps`` come from the definition stored on the run. ``carry`` is the
    previous tick's last output, merged into this tick's first step input.
    """

    host: "Host"
    workflow_id: str
    steps: list[RunStep]
    run_id: str
    workflow_input: dict[str, Any]
    app_id: str | None = None
    policy_id: str | None = None
    policy: dict[str, Any] | None = None
    tick: int = 0
    schedule: dict[str, Any] | None = None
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
    tick: int,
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
            tick=tick,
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
        tick=tick,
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
        tick=ctx.tick,
        attempt=attempt,
        app_id=ctx.app_id,
        policy_id=ctx.policy_id,
        policy=dict(ctx.policy) if ctx.policy is not None else None,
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
    tick: int,
    workflow_input: dict[str, Any],
    input_snapshot: dict[str, Any],
) -> str:
    """Envelope sent to an agent step.

    ``input`` is the coerced step input (``workflow_input`` merged with the prior
    step's output, or for a tick's first step the previous tick's last output).
    A ``skill_name`` adds the load-this-skill-first instructions.
    """
    payload: dict[str, Any] = {
        "workflow_id": workflow_id,
        "workflow_run_id": run_id,
        "tick": tick,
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
    """The one shape every workflow runs: a linear forward pipeline, per tick."""

    async def run(self, ctx: WorkflowExecutionContext) -> dict[str, Any] | None:
        """Run one tick and settle the run; None when the run had already ended."""
        store = _store(ctx.host)
        run_id = ctx.run_id
        now = time.time()
        if not await store.mark_run_started(run_id, now):
            return None
        expires_at = _expires_at(ctx.schedule)
        if expires_at is not None and now >= expires_at:
            await store.finish_run(run_id, status=RUN_EXPIRED, finished_at=now)
            return _outcome(ctx, RUN_EXPIRED, ctx.carry or {})

        try:
            result = await self._run_tick(ctx, store)
        except RunCancelled:
            await store.finish_run(run_id, status=RUN_CANCELLED, finished_at=time.time())
            return _outcome(ctx, RUN_CANCELLED, ctx.carry or {})

        now = time.time()
        if ctx.schedule is None or result.get("done") is True:
            await store.finish_run(
                run_id, status=RUN_COMPLETED, result=result, finished_at=now
            )
            return _outcome(ctx, RUN_COMPLETED, result)
        if ctx.cancelled.is_set():
            await store.finish_run(
                run_id, status=RUN_CANCELLED, result=result, finished_at=now
            )
            return _outcome(ctx, RUN_CANCELLED, result)
        next_tick_at = now + float(ctx.schedule["every"])
        if expires_at is not None and next_tick_at > expires_at:
            await store.finish_run(run_id, status=RUN_EXPIRED, result=result, finished_at=now)
            return _outcome(ctx, RUN_EXPIRED, result)
        await store.mark_run_waiting(
            run_id, tick=ctx.tick + 1, next_tick_at=next_tick_at, result=result
        )
        return _outcome(ctx, "waiting", result)

    async def _run_tick(
        self, ctx: WorkflowExecutionContext, store: WorkflowStore
    ) -> dict[str, Any]:
        recorded = {
            step.step_id: step for step in await store.get_run_steps(ctx.run_id, tick=ctx.tick)
        }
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
            "tick": ctx.tick,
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
                        tick=ctx.tick,
                        workflow_input=ctx.workflow_input,
                        input_snapshot=input_snapshot,
                    ),
                    structured_output=serialize_structured_output(step.output_schema),
                    workflow_id=wf_id,
                    workflow_run_id=run_id,
                    task_id=step.step_id,
                    # Never the origin session: ticks don't write to its board.
                    session_id=run_session_id(run_id),
                    app_id=ctx.app_id,  # type: ignore[arg-type]
                    policy_id=ctx.policy_id,  # type: ignore[arg-type]
                    policy=ctx.policy,  # type: ignore[arg-type]
                    tick=ctx.tick,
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
                    tick=ctx.tick,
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


def _expires_at(schedule: dict[str, Any] | None) -> float | None:
    if not schedule:
        return None
    return float(schedule["expires_at"])


def _outcome(ctx: WorkflowExecutionContext, status: str, result: dict[str, Any]) -> dict[str, Any]:
    return {
        "workflow_id": ctx.workflow_id,
        "run_id": ctx.run_id,
        "tick": ctx.tick,
        "status": status,
        "result": result,
        "completed_at": time.time(),
    }


FORWARD_PIPELINE_STRATEGY = ForwardPipelineStrategy()


class WorkflowRunner:
    """Runs a host's workflow ticks as tasks on the host and wakes due runs."""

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
        """Stop a tick in flight at its next step boundary; False if none runs."""
        cancelled = self._cancels.get(run_id)
        if cancelled is None:
            return False
        cancelled.set()
        return True

    async def start(self, run: WorkflowRunRecord) -> None:
        """Run ``run``'s current tick, unless one already runs.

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
            await self.post_exit(run.run_id)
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
            tick=run.tick,
            schedule=run.schedule,
            max_attempts=run.max_attempts,
            carry=dict(run.result) if run.tick > 0 and run.result else None,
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
        """Continue this runner's queued and running runs and start the scheduler."""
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
                await self.post_exit(run.run_id)
                continue
            await self.start(run)
        if self._scheduler is None:
            self._scheduler = asyncio.create_task(
                self._schedule(), name=f"mash-workflow-scheduler-{self._runner_id}"
            )

    async def start_due(self) -> None:
        """Start every waiting run whose next tick is due."""
        store = _store(self._host)
        for run in await store.list_due_runs(
            runner_run_id_prefix(self._runner_id), time.time()
        ):
            await self.start(run)

    async def _schedule(self) -> None:
        store = _store(self._host)
        prefix = runner_run_id_prefix(self._runner_id)
        while True:
            self._wake.clear()
            timeout = SCHEDULER_MAX_SLEEP_SECONDS
            try:
                await self.start_due()
                due = await store.next_tick_due_at(prefix)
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
        # A cancelled tick stays running in the store; the next start continues it.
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
        await self.post_exit(ctx.run_id)

    async def post_exit(self, run_id: str) -> None:
        """Post an ended run's exit event to the session that started it.

        The event id is ``run:<run_id>:exit``, so posting it again is a no-op.
        A run that hasn't ended, has no origin session, or names no app or
        policy posts nothing. A failed post is logged; the run stays ended.
        """
        try:
            run = await _store(self._host).get_run(run_id)
            events = getattr(self._host, "get_event_service", lambda: None)()
            if (
                run is None
                or run.status not in RUN_TERMINAL
                or not run.origin_session_id
                or not run.app_id
                or not run.policy_id
                or events is None
            ):
                return
            from mash.runtime.requests import SOURCE_WORKFLOW
            from mash.sessions.service import NewEvent

            await events.post_event(
                run.origin_session_id,
                NewEvent(
                    event_id=f"run:{run.run_id}:exit",
                    app_id=run.app_id,
                    policy_id=run.policy_id,
                    message=exit_message(run),
                    # The run as it ended: what the companion reports from.
                    metadata={
                        "run_id": run.run_id,
                        "workflow_id": run.workflow_id,
                        "status": run.status,
                        "exit_reason": run.exit_reason,
                        "error": run.error,
                        "input": run.workflow_input,
                        "schedule": run.schedule,
                        "tick": run.tick,
                        "output": run.result,
                    },
                    source=SOURCE_WORKFLOW,
                ),
            )
        except Exception:
            logger.warning("posting the exit event of run %s failed", run_id, exc_info=True)


def exit_message(run: WorkflowRunRecord) -> str:
    """One line: the workflow, the exit reason and the last output."""
    output = json.dumps(run.result or {}, ensure_ascii=False, sort_keys=True)
    if len(output) > EXIT_OUTPUT_CHARS:
        output = output[: EXIT_OUTPUT_CHARS - 1] + "…"
    reason = run.exit_reason or run.status
    detail = f" Error: {run.error}." if run.error else ""
    return (
        f"Workflow '{run.workflow_id}' run {run.run_id} exited: {reason}.{detail} "
        f"Last output: {output}"
    )


__all__ = [
    "FORWARD_PIPELINE_STRATEGY",
    "ForwardPipelineStrategy",
    "MAX_CONCURRENT_RUNS",
    "RunCancelled",
    "WorkflowExecutionContext",
    "WorkflowRunner",
]
