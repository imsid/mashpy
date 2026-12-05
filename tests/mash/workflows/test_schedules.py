"""Runs and schedules: a run is one pass; a schedule fires runs at cron times."""

from __future__ import annotations

import asyncio
import time
import unittest
from typing import Any, cast

from conftest import _TestWorkflowStore
from pydantic import BaseModel

from mash.policies.models import PolicyNotFoundError
from mash.workflows import (
    CodeStep,
    WorkflowInputValidationError,
    DuplicateWorkflowScheduleError,
    StepContext,
    WorkflowDefinitionError,
    WorkflowRegistry,
    WorkflowResumeNotSupportedError,
    WorkflowScheduleEndedError,
    WorkflowScheduleError,
    WorkflowService,
    WorkflowSpec,
)
from mash.workflows.definition import WorkflowDefinition, resolve_steps
from mash.workflows.engine import (
    FORWARD_PIPELINE_STRATEGY,
    MAX_FAILURES_IN_A_ROW,
    WorkflowExecutionContext,
)
from mash.workflows.runs import make_run_id
from mash.workflows.schedule import next_fire_at
from mash.workflows.store import (
    RUN_CANCELLED,
    RUN_COMPLETED,
    RUN_FAILED,
    RUN_QUEUED,
    WorkflowRunRecord,
)

HOURLY = "0 * * * *"
WATCH = "*/10 * * * *"


class Count(BaseModel):
    seen: int = 0
    stop_at: int = 3


class Checked(BaseModel):
    seen: int
    stop_at: int
    done: bool


class Brief(BaseModel):
    seen: int = 0


class Briefed(BaseModel):
    seen: int
    notify: bool


class Plain(BaseModel):
    seen: int = 0


class _Events:
    def __init__(self) -> None:
        self.posted: list[tuple[str, Any]] = []

    async def post_event(self, session_id: str, new: Any) -> tuple[Any, bool]:
        seen = any(new.event_id == event.event_id for _, event in self.posted)
        if not seen:
            self.posted.append((session_id, new))
        return None, not seen


class _Host:
    def __init__(self) -> None:
        self.registry = WorkflowRegistry()
        self.store = _TestWorkflowStore("postgresql://test/runtime")
        self.events = _Events()
        self.calls: list[tuple[str, int]] = []
        self.fail_times = 0
        self.on_count: Any = None
        self.policies = {"p-1": {}}

        def _count(inp: Count, ctx: StepContext) -> Count:
            self.calls.append(("count", ctx.attempt))
            if self.fail_times:
                self.fail_times -= 1
                raise RuntimeError("flaky")
            if self.on_count is not None:
                self.on_count(ctx)
            return Count(seen=inp.seen + 1, stop_at=inp.stop_at)

        def _check(inp: Count, ctx: StepContext) -> Checked:
            self.calls.append(("check", ctx.attempt))
            return Checked(seen=inp.seen, stop_at=inp.stop_at, done=inp.seen >= inp.stop_at)

        def _brief(inp: Brief, ctx: StepContext) -> Briefed:
            self.calls.append(("brief", ctx.attempt))
            seen = inp.seen + 1
            return Briefed(seen=seen, notify=seen % 2 == 1)

        def _plain(inp: Plain, ctx: StepContext) -> Plain:
            self.calls.append(("plain", ctx.attempt))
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
                workflow_id="brief",
                input_model=Brief,
                steps=[CodeStep(step_id="brief", run=_brief, input=Brief, output=Briefed)],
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

    def get_event_service(self) -> Any:
        return self.events

    async def read_policy(self, policy_id: str) -> dict[str, Any]:
        if policy_id not in self.policies:
            raise PolicyNotFoundError(policy_id)
        return dict(self.policies[policy_id])


IDENTITY = {"origin_session_id": "conv-1", "app_id": "app-1", "policy_id": "p-1"}


class _Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.host = _Host()
        self.service = WorkflowService(self.host.registry, cast(Any, self.host), runner_id="r")
        self.runner = self.service._runner

    async def asyncTearDown(self) -> None:
        await self.service.close()

    async def _settled(self) -> None:
        for _ in range(200):
            if not self.runner._tasks:
                return
            await asyncio.sleep(0.01)
        self.fail("runs did not finish")

    def _posted(self) -> list[Any]:
        return [event for _, event in self.host.events.posted]

    async def _due_now(self, schedule_id: str) -> None:
        """Make the schedule's next run due and fire it."""
        self.host.store._schedules[schedule_id].next_fire_at = time.time() - 1
        await self.runner.start_due()
        await self._settled()


class OneOffRunTests(_Base):
    async def test_a_run_is_one_pass_and_posts_its_exit(self) -> None:
        run = await self.service.start_run("watch", **IDENTITY)
        await self._settled()

        stored = await self.host.store.get_run(run.run_id)
        self.assertEqual(stored.status, RUN_COMPLETED)
        self.assertEqual(stored.result, {"seen": 1, "stop_at": 3, "done": False})
        self.assertEqual([c[0] for c in self.host.calls], ["count", "check"])
        [event] = self._posted()
        self.assertEqual(event.event_id, f"run:{run.run_id}:exit")
        self.assertEqual(event.source, "workflow")
        self.assertEqual(event.metadata["status"], RUN_COMPLETED)
        self.assertNotIn("schedule", event.metadata)
        self.assertIn("ended: completed", event.message)

    async def test_a_failing_step_retries_up_to_max_attempts(self) -> None:
        self.host.fail_times = 2
        run = await self.service.start_run("watch", max_attempts=3)
        await self._settled()

        self.assertEqual((await self.host.store.get_run(run.run_id)).status, RUN_COMPLETED)
        self.assertEqual(self.host.calls[:3], [("count", 1), ("count", 2), ("count", 3)])

    async def test_a_step_out_of_attempts_fails_the_run(self) -> None:
        self.host.fail_times = 2
        run = await self.service.start_run("watch", max_attempts=2)
        await self._settled()

        stored = await self.host.store.get_run(run.run_id)
        self.assertEqual(stored.status, RUN_FAILED)
        self.assertIn("flaky", stored.error)
        self.assertNotIn("check", [c[0] for c in self.host.calls])

    async def test_cancel_stops_a_run_at_the_next_step_boundary(self) -> None:
        self.host.on_count = lambda ctx: self.runner.request_cancel(ctx.run_id)
        run = await self.service.start_run("watch")
        await self._settled()

        self.assertEqual((await self.host.store.get_run(run.run_id)).status, RUN_CANCELLED)
        self.assertEqual([c[0] for c in self.host.calls], ["count"])

    async def test_a_cancelled_run_is_not_started_again(self) -> None:
        run_id = make_run_id("r", "watch")
        await self.host.store.create_run(
            WorkflowRunRecord(
                run_id=run_id,
                workflow_id="watch",
                status=RUN_QUEUED,
                definition=WorkflowDefinition.from_spec(self.host.registry.get("watch")).model_dump(
                    mode="json"
                ),
                created_at=1.0,
            )
        )
        await self.host.store.finish_run(run_id, status=RUN_CANCELLED, finished_at=1.0)

        outcome = await FORWARD_PIPELINE_STRATEGY.run(
            WorkflowExecutionContext(
                host=cast(Any, self.host),
                workflow_id="watch",
                steps=resolve_steps(
                    WorkflowDefinition.from_spec(self.host.registry.get("watch")),
                    self.host.registry,
                ),
                run_id=run_id,
                workflow_input={},
            )
        )

        self.assertIsNone(outcome)
        self.assertEqual(self.host.calls, [])

    async def test_max_attempts_is_bounded(self) -> None:
        for attempts in (0, 6):
            with self.subTest(attempts=attempts), self.assertRaises(ValueError):
                await self.service.start_run("watch", max_attempts=attempts)


class CreateScheduleTests(_Base):
    async def test_the_first_run_is_due_at_the_next_cron_time(self) -> None:
        before = time.time()
        schedule = await self.service.create_schedule("brief", cron=HOURLY, **IDENTITY)

        self.assertEqual(schedule.status, "active")
        self.assertEqual(schedule.cron, HOURLY)
        self.assertIsNone(schedule.until)
        self.assertTrue(schedule.schedule_id.startswith("ms:r:brief:"))
        self.assertEqual(schedule.next_fire_at, next_fire_at(HOURLY, before))
        self.assertEqual(schedule.runs, [])
        self.assertEqual(self.host.calls, [])

    async def test_run_now_starts_the_first_run_at_once(self) -> None:
        schedule = await self.service.create_schedule(
            "watch", cron=WATCH, until=time.time() + 3600, run_now=True, **IDENTITY
        )
        await self._settled()

        self.assertEqual(len(schedule.runs), 1)
        run = schedule.runs[0]
        self.assertEqual(run.run_id, schedule.schedule_id.replace("ms:", "mw:", 1) + "-1")
        self.assertEqual(run.schedule_id, schedule.schedule_id)
        stored = await self.host.store.get_schedule(schedule.schedule_id)
        self.assertEqual(stored.fires, 1)
        self.assertGreater(stored.next_fire_at, time.time())

    async def test_crons_outside_the_bounds_are_rejected(self) -> None:
        now = time.time()
        for cron, until in (
            ("*/2 * * * *", now + 3600),  # under 5 minutes apart
            (WATCH, None),  # more than hourly needs an until
            (WATCH, now + 2 * 86400),  # ... at most 24 hours away
            (HOURLY, now - 1),  # until in the past
            ("0 7 * * * *", None),  # 6 fields
            ("not cron", None),
        ):
            with self.subTest(cron=cron, until=until), self.assertRaises(WorkflowScheduleError):
                await self.service.create_schedule("watch", cron=cron, until=until)
        self.assertEqual(self.host.store._schedules, {})

    async def test_the_last_step_must_output_done_or_notify(self) -> None:
        with self.assertRaisesRegex(WorkflowDefinitionError, "'done', 'notify' or both"):
            await self.service.create_schedule("plain", cron=HOURLY)
        await self.service.create_schedule("watch", cron=HOURLY)
        await self.service.create_schedule("brief", cron=HOURLY)

    async def test_a_dedup_key_admits_one_open_schedule(self) -> None:
        first = await self.service.create_schedule("brief", cron=HOURLY, dedup_key="k")
        with self.assertRaises(DuplicateWorkflowScheduleError) as caught:
            await self.service.create_schedule("brief", cron=HOURLY, dedup_key="k")
        self.assertEqual(caught.exception.existing_schedule.schedule_id, first.schedule_id)

        await self.service.cancel_schedule(first.schedule_id)
        await self.service.create_schedule("brief", cron=HOURLY, dedup_key="k")

    async def test_a_composed_definition_can_be_scheduled(self) -> None:
        definition = WorkflowDefinition.model_validate(
            {
                "workflow_id": "composed-watch",
                "steps": [
                    {"kind": "code", "step_id": "count", "workflow_id": "watch"},
                    {"kind": "code", "step_id": "check", "workflow_id": "watch"},
                ],
            }
        )
        schedule = await self.service.create_schedule(
            definition, cron=WATCH, until=time.time() + 3600, run_now=True
        )
        await self._settled()

        self.assertTrue(schedule.schedule_id.startswith("ms:r:composed-watch:"))
        self.assertEqual(schedule.runs[0].workflow_id, "composed-watch")


class FireAndSettleTests(_Base):
    async def _watch(self, **kw: Any) -> str:
        schedule = await self.service.create_schedule(
            "watch", cron=WATCH, until=time.time() + 3600, **IDENTITY, **kw
        )
        return schedule.schedule_id

    async def test_each_run_starts_from_the_previous_output_until_done(self) -> None:
        schedule_id = await self._watch(run_now=True)
        await self._settled()
        await self._due_now(schedule_id)
        await self._due_now(schedule_id)

        schedule = await self.service.get_schedule(schedule_id)
        self.assertEqual((schedule.status, schedule.end_reason), ("ended", "done"))
        self.assertEqual(schedule.fires, 3)
        self.assertIsNone(schedule.next_fire_at)
        self.assertEqual([run.result["seen"] for run in reversed(schedule.runs)], [1, 2, 3])
        self.assertEqual(schedule.runs[1].status, RUN_COMPLETED)
        # Runs that neither notify nor fail post nothing; the end posts once.
        [event] = self._posted()
        self.assertEqual(event.event_id, f"schedule:{schedule_id}:end")
        self.assertEqual(event.metadata["run_id"], schedule.runs[0].run_id)
        self.assertEqual(event.metadata["schedule"]["end_reason"], "done")
        self.assertIn("ended: done", event.message)

    async def test_an_ended_schedule_fires_no_more(self) -> None:
        schedule_id = await self._watch(run_now=True)
        await self._settled()
        await self.service.cancel_schedule(schedule_id)

        await self._due_now(schedule_id)

        self.assertEqual((await self.host.store.get_schedule(schedule_id)).fires, 1)

    async def test_a_run_reports_when_its_last_step_says_notify(self) -> None:
        schedule = await self.service.create_schedule(
            "brief", cron=HOURLY, run_now=True, **IDENTITY
        )
        await self._settled()
        await self._due_now(schedule.schedule_id)

        # seen 1 notifies, seen 2 doesn't.
        [event] = self._posted()
        self.assertEqual(event.event_id, f"run:{schedule.schedule_id.replace('ms:', 'mw:', 1)}-1:exit")
        self.assertEqual(event.metadata["schedule"]["schedule_id"], schedule.schedule_id)
        self.assertEqual(event.metadata["schedule"]["status"], "active")
        self.assertIn("Next run", event.message)
        stored = await self.host.store.get_schedule(schedule.schedule_id)
        self.assertEqual(stored.status, "active")
        self.assertEqual(stored.last_output, {"seen": 2, "notify": False})

    async def test_failed_runs_report_and_pause_the_schedule_after_three(self) -> None:
        schedule_id = await self._watch()
        self.host.fail_times = 100
        for _ in range(MAX_FAILURES_IN_A_ROW):
            await self._due_now(schedule_id)

        schedule = await self.host.store.get_schedule(schedule_id)
        self.assertEqual((schedule.status, schedule.failures), ("paused", 3))
        self.assertIsNone(schedule.next_fire_at)
        events = self._posted()
        self.assertEqual(len(events), MAX_FAILURES_IN_A_ROW)
        self.assertIn("paused after 3 failed runs", events[-1].message)

        self.host.fail_times = 0
        resumed = await self.service.resume_schedule(schedule_id)
        self.assertEqual((resumed.status, resumed.failures), ("active", 0))
        self.assertIsNotNone(resumed.next_fire_at)

    async def test_a_completed_run_resets_the_failure_count(self) -> None:
        schedule_id = await self._watch()
        self.host.fail_times = 1
        await self._due_now(schedule_id)
        self.assertEqual((await self.host.store.get_schedule(schedule_id)).failures, 1)

        await self._due_now(schedule_id)

        self.assertEqual((await self.host.store.get_schedule(schedule_id)).failures, 0)

    async def test_the_schedule_ends_when_the_next_cron_time_is_past_until(self) -> None:
        schedule = await self.service.create_schedule(
            "watch", cron=WATCH, until=time.time() + 30, run_now=True, **IDENTITY
        )
        await self._settled()

        stored = await self.host.store.get_schedule(schedule.schedule_id)
        if next_fire_at(WATCH, time.time()) <= stored.until:  # pragma: no cover - clock edge
            self.skipTest("a cron time falls within the next 30 seconds")
        self.assertEqual((stored.status, stored.end_reason), ("ended", "until"))
        [event] = self._posted()
        self.assertEqual(event.event_id, f"schedule:{schedule.schedule_id}:end")

    async def test_start_due_fires_only_due_schedules(self) -> None:
        due = await self._watch()
        later = await self._watch()
        await self._due_now(due)

        self.assertEqual((await self.host.store.get_schedule(due)).fires, 1)
        self.assertEqual((await self.host.store.get_schedule(later)).fires, 0)

    async def test_a_missing_policy_ends_the_schedule(self) -> None:
        schedule_id = await self._watch()
        del self.host.policies["p-1"]

        await self._due_now(schedule_id)

        schedule = await self.host.store.get_schedule(schedule_id)
        self.assertEqual((schedule.status, schedule.end_reason, schedule.fires), ("ended", "failed", 0))
        [event] = self._posted()
        self.assertIn("no longer exists", event.message)

    async def test_recover_settles_a_run_that_ended_unsettled(self) -> None:
        schedule_id = await self._watch()
        settle = self.runner.settle

        async def _skip(_run_id: str) -> None:
            return None

        self.runner.settle = _skip  # type: ignore[method-assign]
        await self._due_now(schedule_id)
        self.assertIsNone((await self.host.store.get_schedule(schedule_id)).next_fire_at)

        self.runner.settle = settle  # type: ignore[method-assign]
        await self.runner.recover()

        schedule = await self.host.store.get_schedule(schedule_id)
        self.assertEqual(schedule.settled_run_id, schedule.last_run_id)
        self.assertIsNotNone(schedule.next_fire_at)

    async def test_a_scheduled_run_is_not_resumed(self) -> None:
        schedule_id = await self._watch()
        self.host.fail_times = 100
        await self._due_now(schedule_id)
        run_id = (await self.host.store.get_schedule(schedule_id)).last_run_id

        with self.assertRaisesRegex(WorkflowResumeNotSupportedError, "next run is its retry"):
            await self.service.resume_run("watch", run_id)


class PauseResumeCancelTests(_Base):
    async def test_pause_stops_firing_and_resume_books_the_next_cron_time(self) -> None:
        schedule = await self.service.create_schedule("brief", cron=HOURLY, **IDENTITY)

        paused = await self.service.pause_schedule(schedule.schedule_id)
        self.assertEqual((paused.status, paused.next_fire_at), ("paused", None))
        await self.runner.start_due()
        self.assertEqual((await self.host.store.get_schedule(schedule.schedule_id)).fires, 0)

        before = time.time()
        resumed = await self.service.resume_schedule(schedule.schedule_id)
        self.assertEqual(resumed.status, "active")
        self.assertEqual(resumed.next_fire_at, next_fire_at(HOURLY, before))

    async def test_a_run_in_flight_while_paused_books_nothing(self) -> None:
        schedule = await self.service.create_schedule(
            "brief", cron=HOURLY, run_now=False, **IDENTITY
        )
        self.host.store._schedules[schedule.schedule_id].next_fire_at = time.time() - 1
        await self.runner.start_due()
        await self.service.pause_schedule(schedule.schedule_id)
        await self._settled()

        stored = await self.host.store.get_schedule(schedule.schedule_id)
        self.assertEqual((stored.status, stored.next_fire_at), ("paused", None))
        self.assertEqual(stored.settled_run_id, stored.last_run_id)

    async def test_a_schedule_resumed_after_until_ends(self) -> None:
        schedule = await self.service.create_schedule(
            "watch", cron=WATCH, until=time.time() + 3600, **IDENTITY
        )
        await self.service.pause_schedule(schedule.schedule_id)
        self.host.store._schedules[schedule.schedule_id].until = time.time() - 1

        resumed = await self.service.resume_schedule(schedule.schedule_id)

        self.assertEqual((resumed.status, resumed.end_reason), ("ended", "until"))

    async def test_cancel_ends_the_schedule_and_stops_its_run(self) -> None:
        schedule = await self.service.create_schedule(
            "watch", cron=WATCH, until=time.time() + 3600, **IDENTITY
        )
        self.host.on_count = lambda ctx: None
        self.host.store._schedules[schedule.schedule_id].next_fire_at = time.time() - 1
        await self.runner.start_due()

        cancelled = await self.service.cancel_schedule(schedule.schedule_id)
        await self._settled()

        self.assertEqual((cancelled.status, cancelled.end_reason), ("ended", "cancelled"))
        events = self._posted()
        self.assertEqual([e.event_id for e in events], [f"schedule:{schedule.schedule_id}:end"])
        with self.assertRaises(WorkflowScheduleEndedError):
            await self.service.pause_schedule(schedule.schedule_id)
        with self.assertRaises(WorkflowScheduleEndedError):
            await self.service.resume_schedule(schedule.schedule_id)
        again = await self.service.cancel_schedule(schedule.schedule_id)
        self.assertEqual(again.status, "ended")

    async def test_list_schedules_filters_by_session_and_status(self) -> None:
        mine = await self.service.create_schedule("brief", cron=HOURLY, **IDENTITY)
        await self.service.create_schedule("brief", cron=HOURLY)
        await self.service.pause_schedule(mine.schedule_id)

        listed = await self.service.list_schedules(origin_session_id="conv-1")
        self.assertEqual([s.schedule_id for s in listed], [mine.schedule_id])
        self.assertEqual(len(await self.service.list_schedules(status="active")), 1)



class EditScheduleTests(_Base):
    async def test_a_new_cron_moves_the_next_run_and_the_rest_stay(self) -> None:
        schedule = await self.service.create_schedule(
            "brief", cron=HOURLY, workflow_input={"seen": 2}, max_attempts=2, **IDENTITY
        )

        before = time.time()
        edited = await self.service.edit_schedule(schedule.schedule_id, cron="30 7 * * *")

        self.assertEqual(edited.cron, "30 7 * * *")
        self.assertEqual(edited.next_fire_at, next_fire_at("30 7 * * *", before))
        self.assertEqual((edited.workflow_input, edited.max_attempts), ({"seen": 2}, 2))
        self.assertIsNone(edited.until)

    async def test_an_end_can_be_set_and_removed(self) -> None:
        schedule = await self.service.create_schedule("brief", cron=HOURLY, **IDENTITY)
        until = time.time() + 7 * 86400

        ended = await self.service.edit_schedule(schedule.schedule_id, until=until)
        self.assertEqual(ended.until, until)
        self.assertEqual(ended.next_fire_at, schedule.next_fire_at)
        endless = await self.service.edit_schedule(schedule.schedule_id, until=None)
        self.assertIsNone(endless.until)

    async def test_an_edit_stays_within_the_cron_bounds(self) -> None:
        schedule = await self.service.create_schedule("brief", cron=HOURLY, **IDENTITY)

        with self.assertRaises(WorkflowScheduleError):
            await self.service.edit_schedule(schedule.schedule_id, cron=WATCH)
        with self.assertRaises(WorkflowScheduleError):
            await self.service.edit_schedule(schedule.schedule_id, cron="* * * * *")
        with self.assertRaises(WorkflowScheduleError):
            await self.service.edit_schedule(schedule.schedule_id, until=time.time() - 1)
        with self.assertRaises(ValueError):
            await self.service.edit_schedule(schedule.schedule_id)
        with self.assertRaises(ValueError):
            await self.service.edit_schedule(schedule.schedule_id, max_attempts=9)
        # A watch with an end within a day passes.
        watch = await self.service.edit_schedule(
            schedule.schedule_id, cron=WATCH, until=time.time() + 3600
        )
        self.assertEqual(watch.cron, WATCH)
        stored = await self.host.store.get_schedule(schedule.schedule_id)
        self.assertEqual(stored.cron, WATCH)

    async def test_a_new_input_is_checked_and_the_next_run_starts_from_it(self) -> None:
        schedule_id = (
            await self.service.create_schedule(
                "watch", cron=WATCH, until=time.time() + 3600, run_now=True,
                workflow_input={"stop_at": 9}, **IDENTITY,
            )
        ).schedule_id
        await self._settled()
        self.assertEqual(
            (await self.host.store.get_schedule(schedule_id)).last_output["seen"], 1
        )

        with self.assertRaises(WorkflowInputValidationError):
            await self.service.edit_schedule(schedule_id, workflow_input={"seen": "many"})
        edited = await self.service.edit_schedule(
            schedule_id, workflow_input={"seen": 5, "stop_at": 9}
        )
        self.assertEqual(edited.workflow_input, {"seen": 5, "stop_at": 9})
        self.assertIsNone(edited.last_output)
        await self._due_now(schedule_id)

        latest = (await self.service.get_schedule(schedule_id)).runs[0]
        self.assertEqual(latest.result["seen"], 6)

    async def test_a_paused_schedule_stays_paused(self) -> None:
        schedule = await self.service.create_schedule("brief", cron=HOURLY, **IDENTITY)
        await self.service.pause_schedule(schedule.schedule_id)

        edited = await self.service.edit_schedule(schedule.schedule_id, cron="0 9 * * *")

        self.assertEqual((edited.status, edited.next_fire_at), ("paused", None))
        before = time.time()
        resumed = await self.service.resume_schedule(schedule.schedule_id)
        self.assertEqual(resumed.next_fire_at, next_fire_at("0 9 * * *", before))

    async def test_a_run_in_flight_books_its_next_run_from_the_new_cron(self) -> None:
        schedule = await self.service.create_schedule("brief", cron=HOURLY, **IDENTITY)
        self.host.store._schedules[schedule.schedule_id].next_fire_at = time.time() - 1
        await self.runner.start_due()
        # The run is in flight: the schedule waits for it, with no next run.
        self.assertIsNone((await self.host.store.get_schedule(schedule.schedule_id)).next_fire_at)

        edited = await self.service.edit_schedule(schedule.schedule_id, cron="0 9 * * *")
        self.assertEqual(edited.cron, "0 9 * * *")
        before = time.time()
        await self._settled()

        stored = await self.host.store.get_schedule(schedule.schedule_id)
        self.assertEqual(stored.next_fire_at, next_fire_at("0 9 * * *", before))

    async def test_an_ended_schedule_is_not_edited(self) -> None:
        schedule = await self.service.create_schedule("brief", cron=HOURLY, **IDENTITY)
        await self.service.cancel_schedule(schedule.schedule_id)

        with self.assertRaises(WorkflowScheduleEndedError):
            await self.service.edit_schedule(schedule.schedule_id, cron="0 9 * * *")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
