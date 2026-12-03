"""Ticks: a run repeats on a schedule until its last step says done, then exits."""

from __future__ import annotations

import asyncio
import time
import unittest
from typing import Any, cast
from unittest.mock import patch

from pydantic import BaseModel

from conftest import _TestWorkflowStore
from mash.workflows import (
    CodeStep,
    StepContext,
    WorkflowDefinitionError,
    WorkflowRegistry,
    WorkflowScheduleError,
    WorkflowService,
    WorkflowSpec,
)
from mash.workflows.definition import WorkflowDefinition, resolve_steps
from mash.workflows.engine import (
    FORWARD_PIPELINE_STRATEGY,
    WorkflowExecutionContext,
    WorkflowRunner,
)
from mash.workflows.runs import make_run_id
from mash.workflows.store import (
    RUN_CANCELLED,
    RUN_COMPLETED,
    RUN_EXPIRED,
    RUN_FAILED,
    RUN_QUEUED,
    RUN_WAITING,
    WorkflowRunRecord,
)


class Count(BaseModel):
    seen: int = 0
    stop_at: int = 3


class Checked(BaseModel):
    seen: int
    stop_at: int
    done: bool


class Plain(BaseModel):
    seen: int = 0


class _Host:
    def __init__(self) -> None:
        self.registry = WorkflowRegistry()
        self.store = _TestWorkflowStore("postgresql://test/runtime")
        self.calls: list[tuple[str, int, int]] = []
        self.fail_times = 0
        self.on_count: Any = None

        def _count(inp: Count, ctx: StepContext) -> Count:
            self.calls.append(("count", ctx.tick, ctx.attempt))
            if self.fail_times:
                self.fail_times -= 1
                raise RuntimeError("flaky")
            if self.on_count is not None:
                self.on_count(ctx)
            return Count(seen=inp.seen + 1, stop_at=inp.stop_at)

        def _check(inp: Count, ctx: StepContext) -> Checked:
            self.calls.append(("check", ctx.tick, ctx.attempt))
            return Checked(seen=inp.seen, stop_at=inp.stop_at, done=inp.seen >= inp.stop_at)

        def _plain(inp: Plain, ctx: StepContext) -> Plain:
            self.calls.append(("plain", ctx.tick, ctx.attempt))
            return Plain(seen=inp.seen + 1)

        self.registry.register(
            WorkflowSpec(
                workflow_id="watch",
                input_model=Count,
                steps=[
                    CodeStep(step_id="count", run=_count, input=Count, output=Count),
                    CodeStep(step_id="check", run=_check, input=Count, output=Checked),
                ],
            )
        )
        self.registry.register(
            WorkflowSpec(
                workflow_id="plain",
                input_model=Plain,
                steps=[CodeStep(step_id="plain", run=_plain, input=Plain, output=Plain)],
            )
        )

    def get_workflow_registry(self) -> WorkflowRegistry:
        return self.registry

    def get_workflow_store(self) -> Any:
        return self.store

    async def read_policy(self, policy_id: str) -> dict[str, Any]:
        del policy_id
        return {}


SCHEDULE = {"every": 300.0, "expires_at": time.time() + 3600}


async def _queue(
    host: _Host,
    workflow_id: str,
    *,
    schedule: dict[str, Any] | None = None,
    max_attempts: int = 1,
    workflow_input: dict[str, Any] | None = None,
) -> str:
    run_id = make_run_id("r", workflow_id)
    await host.store.create_run(
        WorkflowRunRecord(
            run_id=run_id,
            workflow_id=workflow_id,
            status=RUN_QUEUED,
            workflow_input=workflow_input or {},
            definition=WorkflowDefinition.from_spec(host.registry.get(workflow_id)).model_dump(
                mode="json"
            ),
            schedule=schedule,
            max_attempts=max_attempts,
            created_at=1.0,
        )
    )
    return run_id


async def _tick(runner: WorkflowRunner, host: _Host, run_id: str) -> WorkflowRunRecord:
    """Start the run's current tick and wait for it to settle."""
    await runner.start(await host.store.get_run(run_id))
    for _ in range(100):
        if not runner.is_running(run_id):
            break
        await asyncio.sleep(0.01)
    return await host.store.get_run(run_id)


class TickTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.host = _Host()
        self.runner = WorkflowRunner(cast(Any, self.host), runner_id="r")

    async def asyncTearDown(self) -> None:
        await self.runner.close()

    async def test_a_scheduled_run_waits_between_ticks_and_carries_its_output(self) -> None:
        run_id = await _queue(self.host, "watch", schedule=SCHEDULE)

        before = time.time()
        run = await _tick(self.runner, self.host, run_id)
        self.assertEqual(run.status, RUN_WAITING)
        self.assertEqual(run.tick, 1)
        self.assertGreaterEqual(run.next_tick_at, before + 300)
        self.assertEqual(run.result, {"seen": 1, "stop_at": 3, "done": False})

        run = await _tick(self.runner, self.host, run_id)
        self.assertEqual((run.status, run.tick), (RUN_WAITING, 2))
        run = await _tick(self.runner, self.host, run_id)

        self.assertEqual(run.status, RUN_COMPLETED)
        self.assertEqual(run.exit_reason, "done")
        self.assertEqual(run.result, {"seen": 3, "stop_at": 3, "done": True})
        self.assertEqual(
            [call for call in self.host.calls if call[0] == "count"],
            [("count", 0, 1), ("count", 1, 1), ("count", 2, 1)],
        )
        steps = await self.host.store.get_run_steps(run_id)
        self.assertEqual([(s.tick, s.step_id) for s in steps][:2], [(0, "count"), (0, "check")])
        self.assertEqual(len(steps), 6)

    async def test_a_run_without_a_schedule_exits_after_one_tick(self) -> None:
        run_id = await _queue(self.host, "watch")

        run = await _tick(self.runner, self.host, run_id)

        self.assertEqual((run.status, run.exit_reason), (RUN_COMPLETED, "done"))
        self.assertFalse(run.result["done"])

    async def test_a_run_expires_when_its_next_tick_falls_past_expires_at(self) -> None:
        run_id = await _queue(
            self.host, "watch", schedule={"every": 300.0, "expires_at": time.time() + 200}
        )

        run = await _tick(self.runner, self.host, run_id)

        self.assertEqual((run.status, run.exit_reason), (RUN_EXPIRED, "expired"))
        self.assertEqual(run.result["seen"], 1)

    async def test_a_due_run_past_expires_at_expires_without_ticking(self) -> None:
        run_id = await _queue(
            self.host, "watch", schedule={"every": 300.0, "expires_at": time.time() - 1}
        )

        run = await _tick(self.runner, self.host, run_id)

        self.assertEqual(run.status, RUN_EXPIRED)
        self.assertEqual(self.host.calls, [])

    async def test_a_failing_step_retries_up_to_max_attempts(self) -> None:
        self.host.fail_times = 2
        run_id = await _queue(self.host, "watch", max_attempts=3)

        run = await _tick(self.runner, self.host, run_id)

        self.assertEqual(run.status, RUN_COMPLETED)
        self.assertEqual(self.host.calls[:3], [("count", 0, 1), ("count", 0, 2), ("count", 0, 3)])

    async def test_a_step_out_of_attempts_fails_the_run(self) -> None:
        self.host.fail_times = 2
        run_id = await _queue(self.host, "watch", schedule=SCHEDULE, max_attempts=2)

        run = await _tick(self.runner, self.host, run_id)

        self.assertEqual((run.status, run.exit_reason), (RUN_FAILED, "failed"))
        self.assertIn("flaky", run.error)
        self.assertNotIn("check", [call[0] for call in self.host.calls])

    async def test_cancel_stops_a_tick_at_the_next_step_boundary(self) -> None:
        run_id = await _queue(self.host, "watch", schedule=SCHEDULE)
        self.host.on_count = lambda ctx: self.runner.request_cancel(ctx.run_id)

        run = await _tick(self.runner, self.host, run_id)

        self.assertEqual((run.status, run.exit_reason), (RUN_CANCELLED, "cancelled"))
        self.assertEqual([call[0] for call in self.host.calls], ["count"])

    async def test_start_due_starts_only_waiting_runs_that_are_due(self) -> None:
        due = await _queue(self.host, "watch", schedule=SCHEDULE)
        later = await _queue(self.host, "watch", schedule=SCHEDULE)
        await _tick(self.runner, self.host, due)
        await _tick(self.runner, self.host, later)
        self.host.store._runs[due].next_tick_at = time.time() - 1

        await self.runner.start_due()
        for _ in range(100):
            if not self.runner.is_running(due):
                break
            await asyncio.sleep(0.01)

        self.assertEqual((await self.host.store.get_run(due)).tick, 2)
        self.assertEqual((await self.host.store.get_run(later)).tick, 1)

    async def test_a_cancelled_run_is_not_started_again(self) -> None:
        run_id = await _queue(self.host, "watch", schedule=SCHEDULE)
        await self.host.store.finish_run(run_id, status=RUN_CANCELLED, finished_at=1.0)

        outcome = await FORWARD_PIPELINE_STRATEGY.run(_context(self.host, run_id))

        self.assertIsNone(outcome)
        self.assertEqual(self.host.calls, [])


def _context(host: _Host, run_id: str) -> WorkflowExecutionContext:
    run = host.store._runs[run_id]
    return WorkflowExecutionContext(
        host=cast(Any, host),
        workflow_id=run.workflow_id,
        steps=resolve_steps(WorkflowDefinition.model_validate(run.definition), host.registry),
        run_id=run_id,
        workflow_input={},
        schedule=run.schedule,
    )


class StartRunTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.started: list[Any] = []

        async def _record(_runner: Any, run: Any) -> None:
            self.started.append(run)

        starter = patch.object(WorkflowRunner, "start", _record)
        starter.start()
        self.addCleanup(starter.stop)
        self.host = _Host()
        self.service = WorkflowService(self.host.registry, cast(Any, self.host), runner_id="r")

    async def test_a_scheduled_run_stores_its_schedule_and_attempts(self) -> None:
        expires_at = time.time() + 3600
        run = await self.service.start_run(
            "watch", schedule={"every": 600, "expires_at": expires_at}, max_attempts=3
        )

        self.assertEqual(run.schedule, {"every": 600.0, "expires_at": expires_at})
        self.assertEqual(run.max_attempts, 3)
        self.assertEqual(self.started[0].schedule, run.schedule)

    async def test_schedules_outside_the_bounds_are_rejected(self) -> None:
        now = time.time()
        for schedule in (
            {"every": 60, "expires_at": now + 3600},
            {"every": 600, "expires_at": now + 2 * 86400},
            {"every": 600, "expires_at": now - 1},
            {"every": 600},
            {"every": 600, "expires_at": now + 3600, "cron": "* * * * *"},
        ):
            with self.subTest(schedule=schedule), self.assertRaises(WorkflowScheduleError):
                await self.service.start_run("watch", schedule=schedule)
        self.assertEqual(self.started, [])

    async def test_a_workflow_whose_last_step_has_no_done_cannot_be_scheduled(self) -> None:
        with self.assertRaisesRegex(WorkflowDefinitionError, "must output 'done'"):
            await self.service.start_run(
                "plain", schedule={"every": 600, "expires_at": time.time() + 3600}
            )

    async def test_max_attempts_is_bounded(self) -> None:
        for attempts in (0, 6):
            with self.subTest(attempts=attempts), self.assertRaises(ValueError):
                await self.service.start_run("watch", max_attempts=attempts)

    async def test_cancel_ends_a_waiting_run_at_once(self) -> None:
        run = await self.service.start_run(
            "watch", schedule={"every": 600, "expires_at": time.time() + 3600}
        )
        self.host.store._runs[run.run_id].status = RUN_WAITING

        cancelled = await self.service.cancel_run("watch", run.run_id)

        self.assertEqual((cancelled.status, cancelled.exit_reason), (RUN_CANCELLED, "cancelled"))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()


class _Events:
    def __init__(self) -> None:
        self.posted: list[tuple[str, Any]] = []

    async def post_event(self, session_id: str, new: Any) -> tuple[Any, bool]:
        seen = any(new.event_id == event.event_id for _, event in self.posted)
        if not seen:
            self.posted.append((session_id, new))
        return None, not seen


class ExitEventTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.host = _Host()
        self.events = _Events()
        self.host.get_event_service = lambda: self.events  # type: ignore[attr-defined]
        self.runner = WorkflowRunner(cast(Any, self.host), runner_id="r")

    async def asyncTearDown(self) -> None:
        await self.runner.close()

    async def _queue(self, **kw: Any) -> str:
        run_id = await _queue(self.host, "watch", **kw)
        run = self.host.store._runs[run_id]
        run.origin_session_id, run.app_id, run.policy_id = "conv-1", "app-1", "p-1"
        return run_id

    async def test_an_ended_run_posts_its_exit_event_to_its_origin_session(self) -> None:
        run_id = await self._queue()

        await _tick(self.runner, self.host, run_id)
        await self.runner.post_exit(run_id)

        self.assertEqual(len(self.events.posted), 1)
        session_id, event = self.events.posted[0]
        self.assertEqual(session_id, "conv-1")
        self.assertEqual(event.event_id, f"run:{run_id}:exit")
        self.assertEqual(event.source, "workflow")
        self.assertEqual((event.app_id, event.policy_id), ("app-1", "p-1"))
        self.assertEqual(event.metadata["exit_reason"], "done")
        self.assertEqual(event.metadata["output"]["seen"], 1)
        self.assertIn("exited: done", event.message)

    async def test_a_waiting_run_posts_nothing(self) -> None:
        run_id = await self._queue(schedule=SCHEDULE)

        await _tick(self.runner, self.host, run_id)

        self.assertEqual(self.events.posted, [])

    async def test_cancelling_a_waiting_run_posts_a_cancelled_exit(self) -> None:
        run_id = await self._queue(schedule=SCHEDULE)
        await _tick(self.runner, self.host, run_id)
        service = WorkflowService(self.host.registry, cast(Any, self.host), runner_id="r")
        service._runner = self.runner

        await service.cancel_run("watch", run_id)

        self.assertEqual(self.events.posted[0][1].metadata["exit_reason"], "cancelled")


class ComposedRunTests(StartRunTests):
    def _composed(self, workflow_id: str = "composed-watch", **extra: Any) -> WorkflowDefinition:
        return WorkflowDefinition.model_validate(
            {
                "workflow_id": workflow_id,
                "steps": [
                    {"kind": "code", "step_id": "count", "workflow_id": "watch"},
                    {"kind": "code", "step_id": "check", "workflow_id": "watch"},
                ],
                **extra,
            }
        )

    async def test_a_composed_definition_runs_without_being_registered(self) -> None:
        run = await self.service.start_run(
            self._composed(), schedule={"every": 600, "expires_at": time.time() + 3600}
        )

        self.assertEqual(run.workflow_id, "composed-watch")
        self.assertTrue(run.run_id.startswith("mw:r:composed-watch:"))
        self.assertEqual(self.started[0].definition["steps"][0]["workflow_id"], "watch")
        self.assertEqual((await self.service.get_run("composed-watch", run.run_id)).run_id, run.run_id)

    async def test_a_composed_id_must_be_a_slug_and_not_a_registered_id(self) -> None:
        for workflow_id in ("watch", "Has Space", "a:b"):
            with self.subTest(workflow_id=workflow_id), self.assertRaises(WorkflowDefinitionError):
                await self.service.start_run(self._composed(workflow_id))

    async def test_composed_input_is_checked_against_its_schema(self) -> None:
        from mash.workflows import WorkflowInputValidationError

        definition = self._composed(
            input_schema={
                "type": "object",
                "properties": {"stop_at": {"type": "integer"}},
                "required": ["stop_at"],
            }
        )
        with self.assertRaises(WorkflowInputValidationError) as caught:
            await self.service.start_run(definition, workflow_input={"stop_at": "three"})
        self.assertEqual(caught.exception.errors[0]["loc"], ["stop_at"])
