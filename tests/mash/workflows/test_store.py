"""Integration tests for the workflow store (requires Postgres)."""

from __future__ import annotations

import os
import time
import unittest
import uuid
from dataclasses import replace
from typing import Any

from mash.workflows.store import (
    RUN_COMPLETED,
    RUN_QUEUED,
    RUN_RUNNING,
    STEP_COMPLETED,
    STEP_EVENT_COMPLETED,
    STEP_EVENT_STARTED,
    STEP_RUNNING,
    WorkflowRunRecord,
    WorkflowStepRecord,
    WorkflowStore,
)

try:  # pragma: no cover - environment dependent
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None


def _database_url() -> str:
    return os.environ.get(
        "MASH_REAL_DATABASE_URL",
        "postgresql://postgres:postgres@127.0.0.1:5432/mash",
    )


def _require_postgres() -> str:
    if psycopg is None:
        raise unittest.SkipTest("psycopg is not installed")
    database_url = _database_url()
    try:
        with psycopg.connect(database_url, autocommit=True) as conn:
            conn.execute("SELECT 1")
    except Exception as exc:  # pragma: no cover - depends on local postgres
        raise unittest.SkipTest(f"Postgres unavailable: {exc}") from exc
    return database_url


def _cleanup(database_url: str, run_id: str) -> None:
    assert psycopg is not None  # guaranteed by _require_postgres in setup
    with psycopg.connect(database_url, autocommit=True) as conn:
        with conn.cursor() as cursor:
            cursor.execute("DELETE FROM workflow_step_events WHERE run_id = %s", (run_id,))
            cursor.execute("DELETE FROM workflow_steps WHERE run_id = %s", (run_id,))
            cursor.execute("DELETE FROM workflow_runs WHERE run_id = %s", (run_id,))


class WorkflowStoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.database_url = _require_postgres()
        self.store = WorkflowStore(self.database_url)
        await self.store.open()
        self.workflow_id = "changelog"
        self.run_id = f"mw:test:{self.workflow_id}:{uuid.uuid4().hex}"
        self.extra_run_ids: list[str] = []

    async def asyncTearDown(self) -> None:
        await self.store.close()
        _cleanup(self.database_url, self.run_id)
        for run_id in self.extra_run_ids:
            _cleanup(self.database_url, run_id)

    def _run(self, **overrides: Any) -> WorkflowRunRecord:
        record = WorkflowRunRecord(
            run_id=self.run_id,
            workflow_id=self.workflow_id,
            status=RUN_QUEUED,
            workflow_input={"repo_url": "https://example.com/repo"},
            created_at=time.time(),
        )
        return replace(record, **overrides) if overrides else record

    async def test_step_events_and_finishing_wake_the_run_waiters(self) -> None:
        await self.store.create_run(self._run())
        waiter = self.store.register_run_waiter(self.run_id)
        other = self.store.register_run_waiter("some-other-run")
        try:
            await self.store.append_step_event(
                run_id=self.run_id, workflow_id=self.workflow_id, step_id="scan",
                event_type="step.started", at=time.time(),
            )
            self.assertTrue(waiter.is_set())
            waiter.clear()
            await self.store.finish_run(
                self.run_id, status=RUN_COMPLETED, result={}, finished_at=time.time()
            )
            self.assertTrue(waiter.is_set())
            self.assertFalse(other.is_set())
        finally:
            self.store.unregister_run_waiter(self.run_id, waiter)
            self.store.unregister_run_waiter("some-other-run", other)
        self.assertEqual(self.store._run_waiters, {})

    async def test_finished_runs_list_in_finish_order(self) -> None:
        await self.store.create_run(self._run())
        cursor = await self.store.latest_finished_seq()

        await self.store.finish_run(
            self.run_id, status="completed", result={"ok": True}, finished_at=time.time()
        )
        [finished] = [
            item
            for item in await self.store.list_finished_runs(after_seq=cursor, limit=100)
            if item["run"].run_id == self.run_id
        ]
        self.assertEqual(finished["run"].status, "completed")
        self.assertGreater(finished["finished_seq"], cursor)
        self.assertGreaterEqual(await self.store.latest_finished_seq(), finished["finished_seq"])
        self.assertEqual(
            [
                item
                for item in await self.store.list_finished_runs(
                    after_seq=finished["finished_seq"], limit=100
                )
                if item["run"].run_id == self.run_id
            ],
            [],
        )

    async def test_run_lifecycle(self) -> None:
        await self.store.create_run(self._run())
        fetched = await self.store.get_run(self.run_id)
        assert fetched is not None
        self.assertEqual(fetched.status, RUN_QUEUED)
        self.assertEqual(fetched.workflow_input["repo_url"], "https://example.com/repo")

        await self.store.mark_run_started(self.run_id, time.time())
        fetched = await self.store.get_run(self.run_id)
        assert fetched is not None
        self.assertEqual(fetched.status, RUN_RUNNING)
        self.assertIsNotNone(fetched.started_at)

        await self.store.finish_run(
            self.run_id,
            status=RUN_COMPLETED,
            result={"summary": "done", "head_sha": "abc"},
            finished_at=time.time(),
        )
        fetched = await self.store.get_run(self.run_id)
        assert fetched is not None
        self.assertEqual(fetched.status, RUN_COMPLETED)
        self.assertEqual(fetched.result, {"summary": "done", "head_sha": "abc"})
        self.assertIsNotNone(fetched.finished_at)

    async def test_create_run_is_idempotent(self) -> None:
        await self.store.create_run(self._run())
        # A DBOS replay may re-attempt the insert; it must not raise or clobber.
        await self.store.create_run(self._run(status=RUN_RUNNING))
        fetched = await self.store.get_run(self.run_id)
        assert fetched is not None
        self.assertEqual(fetched.status, RUN_QUEUED)

    async def test_step_upsert_threads_snapshots(self) -> None:
        await self.store.create_run(self._run())
        await self.store.upsert_step(
            WorkflowStepRecord(
                run_id=self.run_id,
                workflow_id=self.workflow_id,
                step_id="scan",
                ordinal=0,
                kind="code",
                status=STEP_RUNNING,
                input_snapshot={"repo_url": "https://example.com/repo"},
                started_at=time.time(),
            )
        )
        await self.store.upsert_step(
            WorkflowStepRecord(
                run_id=self.run_id,
                workflow_id=self.workflow_id,
                step_id="scan",
                ordinal=0,
                kind="code",
                status=STEP_COMPLETED,
                input_snapshot={"repo_url": "https://example.com/repo"},
                output_snapshot={"head_sha": "abc", "files_changed": ["a.py"]},
                finished_at=time.time(),
            )
        )
        steps = await self.store.get_run_steps(self.run_id)
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0].status, STEP_COMPLETED)
        self.assertEqual(
            steps[0].output_snapshot,
            {"head_sha": "abc", "files_changed": ["a.py"]},
        )
        # started_at is preserved across the upsert.
        self.assertIsNotNone(steps[0].started_at)

    async def test_step_events_seq_is_monotonic(self) -> None:
        await self.store.create_run(self._run())
        seq1 = await self.store.append_step_event(
            run_id=self.run_id,
            workflow_id=self.workflow_id,
            step_id="scan",
            event_type=STEP_EVENT_STARTED,
            at=time.time(),
        )
        seq2 = await self.store.append_step_event(
            run_id=self.run_id,
            workflow_id=self.workflow_id,
            step_id="scan",
            event_type=STEP_EVENT_COMPLETED,
            at=time.time(),
            payload={"ok": True},
        )
        self.assertEqual((seq1, seq2), (1, 2))
        events = await self.store.list_step_events(self.run_id, step_id="scan")
        self.assertEqual([e.event_type for e in events], [STEP_EVENT_STARTED, STEP_EVENT_COMPLETED])
        after = await self.store.list_step_events(self.run_id, step_id="scan", after_seq=1)
        self.assertEqual([e.seq for e in after], [2])

    async def test_list_runs_filters_and_orders(self) -> None:
        await self.store.create_run(self._run())
        runs = await self.store.list_runs(self.workflow_id, limit=50)
        self.assertTrue(any(r.run_id == self.run_id for r in runs))
        completed = await self.store.list_runs(self.workflow_id, status=RUN_COMPLETED)
        self.assertFalse(any(r.run_id == self.run_id for r in completed))

    async def test_list_runs_without_a_workflow_lists_every_workflows_runs(self) -> None:
        await self.store.create_run(self._run(created_at=time.time()))
        other_run_id = f"mw:test:other-{uuid.uuid4().hex[:8]}:{uuid.uuid4().hex}"
        self.extra_run_ids.append(other_run_id)
        await self.store.create_run(
            self._run(
                run_id=other_run_id,
                workflow_id=other_run_id.split(":")[2],
                created_at=time.time() + 1,
            )
        )
        runs = await self.store.list_runs(None, limit=200)
        ids = [r.run_id for r in runs]
        self.assertLess(ids.index(other_run_id), ids.index(self.run_id))

    async def test_get_latest_runs_returns_newest_run_per_workflow(self) -> None:
        await self.store.create_run(self._run(created_at=1.0))
        newer_run_id = f"mw:test:{self.workflow_id}:{uuid.uuid4().hex}"
        self.extra_run_ids.append(newer_run_id)
        await self.store.create_run(
            self._run(run_id=newer_run_id, created_at=2.0, status=RUN_COMPLETED)
        )

        latest = await self.store.get_latest_runs([self.workflow_id, "missing"])

        self.assertEqual(latest[self.workflow_id].run_id, newer_run_id)
        self.assertNotIn("missing", latest)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()


class WorkflowScheduleStoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        from mash.workflows.runs import make_schedule_id

        self.database_url = _require_postgres()
        self.store = WorkflowStore(self.database_url)
        await self.store.open()
        self.runner_id = f"t{uuid.uuid4().hex[:8]}"
        self.prefix = f"ms:{self.runner_id}:"
        self.schedule_id = make_schedule_id(self.runner_id, "brief")

    async def asyncTearDown(self) -> None:
        await self.store.close()
        assert psycopg is not None
        with psycopg.connect(self.database_url, autocommit=True) as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "DELETE FROM workflow_runs WHERE starts_with(run_id, %s)",
                    (f"mw:{self.runner_id}:",),
                )
                cursor.execute(
                    "DELETE FROM workflow_schedules WHERE starts_with(schedule_id, %s)",
                    (self.prefix,),
                )

    def _schedule(self, **overrides: Any) -> Any:
        from mash.workflows.store import WorkflowScheduleRecord

        record = WorkflowScheduleRecord(
            schedule_id=self.schedule_id,
            workflow_id="brief",
            cron="0 7 * * *",
            status="active",
            workflow_input={"topic": "news"},
            next_fire_at=time.time() - 1,
            dedup_key="k",
            created_at=time.time(),
        )
        return replace(record, **overrides) if overrides else record

    def _make_run(self, schedule: Any) -> WorkflowRunRecord:
        from mash.workflows.runs import schedule_run_id

        return WorkflowRunRecord(
            run_id=schedule_run_id(schedule.schedule_id, schedule.fires + 1),
            workflow_id=schedule.workflow_id,
            status=RUN_QUEUED,
            workflow_input=dict(schedule.workflow_input),
            schedule_id=schedule.schedule_id,
            carry=schedule.last_output,
            created_at=time.time(),
        )

    async def test_a_schedule_fires_settles_and_fires_again(self) -> None:
        await self.store.create_schedule(self._schedule())
        due = await self.store.list_due_schedules(self.prefix, time.time())
        self.assertEqual([s.schedule_id for s in due], [self.schedule_id])

        run = await self.store.fire_schedule(
            self.schedule_id, now=time.time(), make_run=self._make_run
        )
        assert run is not None
        self.assertTrue(run.run_id.endswith("-1"))
        # Fired: no longer due, and firing again is a no-op.
        self.assertIsNone(
            await self.store.fire_schedule(self.schedule_id, now=time.time(), make_run=self._make_run)
        )
        stored = await self.store.get_schedule(self.schedule_id)
        assert stored is not None
        self.assertEqual((stored.fires, stored.last_run_id, stored.next_fire_at), (1, run.run_id, None))
        self.assertEqual(await self.store.list_unsettled_schedules(self.prefix), [])

        await self.store.finish_run(
            run.run_id, status=RUN_COMPLETED, result={"notify": True}, finished_at=time.time()
        )
        unsettled = await self.store.list_unsettled_schedules(self.prefix)
        self.assertEqual([s.schedule_id for s in unsettled], [self.schedule_id])

        values = {
            "settled_run_id": run.run_id,
            "failures": 0,
            "last_output": {"notify": True},
            "status": "active",
            "next_fire_at": time.time() - 1,
        }
        settled = await self.store.update_schedule(
            self.schedule_id, statuses={"active"}, values=values, unsettled_run_id=run.run_id
        )
        assert settled is not None
        self.assertEqual(settled.last_output, {"notify": True})
        # Settling is once per run.
        self.assertIsNone(
            await self.store.update_schedule(
                self.schedule_id, statuses={"active"}, values=values, unsettled_run_id=run.run_id
            )
        )

        second = await self.store.fire_schedule(
            self.schedule_id, now=time.time(), make_run=self._make_run
        )
        assert second is not None
        self.assertTrue(second.run_id.endswith("-2"))
        self.assertEqual(second.carry, {"notify": True})
        runs = await self.store.list_runs(None, schedule_id=self.schedule_id)
        self.assertEqual([r.run_id for r in runs], [second.run_id, run.run_id])
        self.assertEqual(runs[0].carry, {"notify": True})

    async def test_a_dedup_key_admits_one_open_schedule(self) -> None:
        from mash.workflows.runs import make_schedule_id
        from mash.workflows.store import ScheduleDeduplicatedError

        await self.store.create_schedule(self._schedule())
        other = make_schedule_id(self.runner_id, "brief")
        with self.assertRaises(ScheduleDeduplicatedError) as caught:
            await self.store.create_schedule(self._schedule(schedule_id=other))
        self.assertEqual(caught.exception.schedule_id, self.schedule_id)

        await self.store.update_schedule(
            self.schedule_id, statuses={"active", "paused"}, values={"status": "ended"}
        )
        await self.store.create_schedule(self._schedule(schedule_id=other))

    async def test_an_edit_applies_only_while_the_expected_values_hold(self) -> None:
        await self.store.create_schedule(self._schedule())
        stored = await self.store.get_schedule(self.schedule_id)
        assert stored is not None
        edit = {"cron": "30 8 * * *", "until": None, "workflow_input": {"seen": 4},
                "max_attempts": 2, "last_output": None}

        stale = await self.store.update_schedule(
            self.schedule_id, statuses={"active"}, values=edit,
            expected={"next_fire_at": (stored.next_fire_at or 0) + 60},
        )
        self.assertIsNone(stale)
        edited = await self.store.update_schedule(
            self.schedule_id, statuses={"active"}, values=edit,
            expected={"next_fire_at": stored.next_fire_at},
        )
        assert edited is not None
        self.assertEqual(
            (edited.cron, edited.workflow_input, edited.max_attempts),
            ("30 8 * * *", {"seen": 4}, 2),
        )
        # A null expected value matches a null column.
        await self.store.update_schedule(
            self.schedule_id, statuses={"active"}, values={"next_fire_at": None}
        )
        self.assertIsNotNone(
            await self.store.update_schedule(
                self.schedule_id, statuses={"active"}, values={"max_attempts": 3},
                expected={"next_fire_at": None},
            )
        )

    async def test_a_paused_schedule_is_not_due(self) -> None:
        await self.store.create_schedule(self._schedule(status="paused"))

        self.assertEqual(await self.store.list_due_schedules(self.prefix, time.time()), [])
        self.assertIsNone(
            await self.store.fire_schedule(self.schedule_id, now=time.time(), make_run=self._make_run)
        )
        listed = await self.store.list_schedules(status="paused", workflow_id="brief")
        self.assertIn(self.schedule_id, [s.schedule_id for s in listed])
