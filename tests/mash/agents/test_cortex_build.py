"""cortex-build: collect, curate and write over the test stores, with a stubbed curator."""

from __future__ import annotations

import inspect
import json
import os
import unittest
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from conftest import build_test_stores
from mash.agents.cortex import (
    CORTEX_AGENT_ID,
    CORTEX_BUILD_WORKFLOW_ID,
    CortexConflictError,
    CortexEntry,
    CortexRuntimeContext,
    CortexSettings,
    CortexStore,
    CuratorOutput,
    EntryChange,
    build_cortex_build_workflow,
)
from mash.agents.cortex import workflows as cortex_workflows
from mash.runtime import HostBuilder
from mash.runtime.events import RuntimeEvent, RuntimeEventType
from mash.runtime.structured_output import serialize_structured_output
from mash.testing.runtime_fixtures import DEFAULT_POLICY, build_spec
from mash.workflows import StepContext

TEST_URL = "postgresql://test/runtime"

try:  # pragma: no cover - environment dependent
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None


class _Curator:
    """Stands in for cortex-agent: records the request, returns a fixed output."""

    def __init__(self, output: dict[str, Any]) -> None:
        self.output = output
        self.requests: list[dict[str, Any]] = []

    async def post(self, host: Any, **kwargs: Any) -> str:
        self.requests.append(kwargs)
        return f"req-{kwargs['workflow_run_id']}-{kwargs['task_id']}"

    async def collect(self, host: Any, agent_id: str, request_id: str) -> dict[str, Any]:
        return {"response": {"text": "", "structured_output": self.output}}


class _CortexBuildFixture(unittest.IsolatedAsyncioTestCase):
    """Test stores, a Cortex context over them, and a stubbed curator."""

    async def asyncSetUp(self) -> None:
        self.runtime_store, self.memory_store = build_test_stores()
        self.store = CortexStore(TEST_URL)
        host = SimpleNamespace(
            runner_id="runner-1",
            runtime_database_url=TEST_URL,
            get_memory_store=lambda agent_id: self.memory_store,
            get_runtime_store=lambda: self.runtime_store,
        )
        self.context = CortexRuntimeContext(
            settings=CortexSettings(profile_max_chars=50), host=host, store=self.store
        )
        self.workflow = build_cortex_build_workflow(self.context)
        self.curator = _Curator({"profile": "", "upserts": [], "deletes": []})
        for name, fake in (
            ("post_inline_agent_request", self.curator.post),
            ("collect_terminal_payload", self.curator.collect),
        ):
            p = patch.object(cortex_workflows, name, fake)
            p.start()
            self.addCleanup(p.stop)

    async def _turn(
        self,
        trace_id: str,
        *,
        app_id: str | None = "app-1",
        created_at: float,
        agent_id: str = "assistant",
        workflow_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        message: str = "hello",
    ) -> None:
        await self.memory_store.append_entry(
            trace_id=trace_id,
            session_id="s-1",
            agent_id=agent_id,
            user_message=message,
            agent_response=f"reply to {message}",
            signals={},
            context_tokens=0,
            metadata=metadata,
            workflow_id=workflow_id,
            app_id=app_id,
        )
        self.memory_store._turns[-1]["created_at"] = created_at

    async def _event(self, trace_id: str, event_type: str, payload: dict[str, Any], **kw: Any) -> None:
        await self.runtime_store.append_event(
            RuntimeEvent(
                agent_id="assistant",
                request_id=f"req-{trace_id}",
                trace_id=trace_id,
                session_id="s-1",
                event_type=event_type,
                payload=payload,
                **kw,
            )
        )

    async def _run(
        self, run_id: str = "run-1", app_id: str = "app-1", **workflow_input: Any
    ) -> dict[str, Any]:
        prev: dict[str, Any] = {}
        self.outputs: dict[str, dict[str, Any]] = {}
        for step in self.workflow.steps:
            inp = step.input.model_validate({**workflow_input, **prev})
            ctx = StepContext(
                run_id=run_id,
                step_id=step.step_id,
                workflow_input=workflow_input,
                app_id=app_id,
                policy_id="p-1",
                policy=DEFAULT_POLICY,
            )
            result = step.run(inp, ctx)
            if inspect.isawaitable(result):
                result = await result
            prev = step.output.model_validate(result).model_dump(mode="json")
            self.outputs[step.step_id] = prev
        return prev

class CortexBuildTests(_CortexBuildFixture):
    async def _tool(
        self, trace_id: str, name: str, call_id: str, arguments: dict[str, Any], **result: Any
    ) -> None:
        attributes = {"gen_ai.tool.name": name, "gen_ai.tool.call.id": call_id}
        await self._event(
            trace_id,
            RuntimeEventType.EXECUTE_TOOL_START.value,
            {"arguments": arguments, "attributes": attributes},
        )
        await self._event(
            trace_id,
            RuntimeEventType.EXECUTE_TOOL_END.value,
            {"status": "ok", "attributes": attributes, "result": result},
        )

    async def test_collect_takes_the_apps_own_turns_and_tool_names(self) -> None:
        await self._turn("t-1", created_at=1.0, message="I use metric")
        await self._turn("t-2", created_at=2.0, message="I work at Acme")
        await self._turn("t-wf", created_at=3.0, workflow_id="wf")
        await self._turn("t-exit", created_at=4.0, metadata={"source": "workflow"})
        await self._turn("t-other", app_id="app-2", created_at=5.0)
        for call_id in ("c1", "c2"):
            await self._tool("t-1", "convert", call_id, {"to": "km"}, content="12 km")

        await self._run()

        bundle = self.outputs["collect"]
        self.assertEqual([t["trace_id"] for t in bundle["turns"]], ["t-1", "t-2"])
        self.assertEqual(bundle["turns"][0]["tools"], ["convert"])
        self.assertEqual((bundle["base_version"], bundle["through"], bundle["remaining"]), (0, 2.0, 0))
        [request] = self.curator.requests
        self.assertEqual(request["agent_id"], CORTEX_AGENT_ID)
        self.assertEqual(request["workflow_id"], CORTEX_BUILD_WORKFLOW_ID)
        self.assertIn("I work at Acme", request["message"])
        self.assertNotIn("12 km", request["message"])
        self.assertNotIn("t-other", request["message"])

    async def test_collect_keeps_every_answer_the_user_gave(self) -> None:
        await self._turn("t-1", created_at=1.0)
        for index in range(25):
            await self._tool("t-1", "query", f"q{index}", {}, content="rows")
        await self._tool(
            "t-1", "AskUser", "a1", {"question": "Which category?"}, content="Put it under travel"
        )
        await self._tool(
            "t-1", "AskUser", "a2", {"question": "Still there?"},
            content="", metadata={"timed_out": True},
        )

        await self._run()

        [turn] = self.outputs["collect"]["turns"]
        self.assertEqual(
            turn["user_answers"],
            [{"question": "Which category?", "answer": "Put it under travel"}],
        )
        self.assertEqual(turn["tools"], ["query"])
        self.assertIn("Put it under travel", self.curator.requests[0]["message"])

    async def test_later_builds_see_the_messages_earlier_ones_covered(self) -> None:
        await self._turn("t-1", created_at=1.0, message="what is the cutoff?")
        await self._turn("t-2", created_at=2.0, message="x" * 2_000)
        await self._run()
        self.assertEqual(self.outputs["collect"]["earlier_messages"], [])
        await self._turn("t-3", created_at=3.0, message="cutoff again?")

        await self._run(run_id="run-2")

        bundle = self.outputs["collect"]
        self.assertEqual([t["trace_id"] for t in bundle["turns"]], ["t-3"])
        earlier = bundle["earlier_messages"]
        self.assertEqual([m["trace_id"] for m in earlier], ["t-1", "t-2"])
        self.assertLess(len(earlier[1]["user_message"]), 600)
        self.assertIn("what is the cutoff?", self.curator.requests[1]["message"])

    async def test_the_curator_reads_dates(self) -> None:
        await self._turn("t-1", created_at=1_798_300_800.0)
        self.store._mem.profiles["app-1"] = "old"
        self.store._mem.apps["app-1"] = {"built_through": 0.0, "version": 1}
        self.store._mem.entries["e-1"] = CortexEntry(
            entry_id="e-1", app_id="app-1", topic="t", content="c", origin="build",
            updated_at=1_798_300_800.0 - 86_400,
        )
        with patch.object(cortex_workflows.time, "time", return_value=1_799_000_000.0):
            await self._run()

        request = json.loads(self.curator.requests[0]["message"])
        self.assertEqual(request["turns"][0]["created_at"], "2026-12-26T16:00Z")
        self.assertEqual(request["entries"][0]["updated_at"], "2026-12-25T16:00Z")
        self.assertEqual(request["built_at"], "2027-01-03T18:13Z")

    async def test_earlier_messages_keep_the_latest_that_fit(self) -> None:
        for index in range(5):
            await self._turn(f"t-{index}", created_at=float(index + 1))
        await self._run()
        await self._turn("t-new", created_at=9.0)

        with patch.object(cortex_workflows, "_EARLIER_MAX_CHARS", 250):
            await self._run(run_id="run-2")

        earlier = [m["trace_id"] for m in self.outputs["collect"]["earlier_messages"]]
        self.assertEqual(earlier, ["t-3", "t-4"])

    async def test_limit_leaves_the_rest_for_the_next_run(self) -> None:
        for index in range(3):
            await self._turn(f"t-{index}", created_at=float(index + 1))

        result = await self._run(limit=2)

        self.assertEqual(result["turns_covered"], 2)
        self.assertEqual(result["remaining"], 1)
        self.assertEqual((await self.store.load("app-1")).built_through, 2.0)

    async def test_no_new_turns_skips_the_curator_and_writes_nothing(self) -> None:
        result = await self._run()

        self.assertEqual(self.curator.requests, [])
        self.assertEqual(result, {
            "app_id": "app-1", "turns_covered": 0, "entries_written": 0,
            "entries_deleted": 0, "remaining": 0, "notify": False,
        })
        self.assertEqual((await self.store.load("app-1")).version, 0)

    async def test_build_writes_profile_and_entries_and_keeps_pinned_entries(self) -> None:
        await self._turn("t-1", created_at=1.0)
        mem = self.store._mem
        mem.profiles["app-1"] = "old"
        mem.apps["app-1"] = {"built_through": 0.0, "version": 3}
        for entry_id, origin, content in (
            ("e-build", "build", "Uses imperial"),
            ("e-stale", "build", "Lives in Paris"),
            ("e-app", "app", "Plan: enterprise"),
        ):
            mem.entries[entry_id] = CortexEntry(
                entry_id=entry_id, app_id="app-1", topic="t", content=content, origin=origin
            )
        source = {"agent_id": "assistant", "session_id": "s-1", "trace_id": "t-1"}
        self.curator.output = {
            "profile": "Uses metric units. " * 10,
            "upserts": [
                {"entry_id": "e-build", "topic": "units", "content": "Uses metric", "sources": [source]},
                {"entry_id": None, "topic": "work", "content": "Works at Acme", "sources": [source]},
                {"entry_id": "e-app", "topic": "plan", "content": "Plan: free", "sources": []},
            ],
            "deletes": ["e-stale", "e-app"],
        }

        result = await self._run()

        self.assertEqual((result["entries_written"], result["entries_deleted"]), (2, 1))
        snapshot = await self.store.load("app-1")
        self.assertEqual(snapshot.version, 4)
        self.assertEqual(snapshot.built_through, 1.0)
        self.assertEqual(len(snapshot.profile), 50)
        contents = {e.content: e.origin for e in snapshot.entries}
        self.assertEqual(
            contents, {"Uses metric": "build", "Works at Acme": "build", "Plan: enterprise": "app"}
        )
        # Pinned app entries reach the curator as fixed facts.
        self.assertIn('"origin": "app"', self.curator.requests[0]["message"])

        # The watermark moved, so a second run finds nothing new.
        self.curator.requests.clear()
        await self._run(run_id="run-2")
        self.assertEqual(self.curator.requests, [])

    async def test_write_fails_when_cortex_changed_after_collect(self) -> None:
        await self._turn("t-1", created_at=1.0)
        original = self.workflow.steps[1].run

        async def curate_then_app_edit(inp, ctx):
            output = await original(inp, ctx)
            self.store._mem.profiles["app-1"] = ""
            self.store._mem.apps["app-1"] = {"built_through": 0.0, "version": 1}
            return output

        object.__setattr__(self.workflow.steps[1], "run", curate_then_app_edit)

        with self.assertRaises(CortexConflictError):
            await self._run()

    async def test_retried_write_returns_its_stored_result(self) -> None:
        kwargs = dict(
            app_id="app-1", run_id="run-1", base_version=0, built_through=1.0, profile="p",
            upserts=[EntryChange(topic="t", content="c")], deletes=[],
            result={"app_id": "app-1", "turns_covered": 1, "remaining": 0},
        )

        first = await self.store.apply_build(**kwargs)
        second = await self.store.apply_build(**kwargs)

        self.assertEqual(first, second)
        self.assertEqual((await self.store.load("app-1")).version, 1)
        self.assertEqual(len((await self.store.load("app-1")).entries), 1)


class CortexBuildEngineTests(_CortexBuildFixture):
    """The same workflow through the forward engine."""

    RUNNER = "runner-cortex"

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        from mash.workflows import WorkflowRegistry
        from mash.workflows.store import WorkflowStore

        self.url = _postgres_url()
        self.workflow_store = WorkflowStore(self.url)
        await self.workflow_store.open()
        registry = WorkflowRegistry()
        registry.register(self.workflow)
        self.engine_host = SimpleNamespace(
            runtime_database_url=self.url,
            get_workflow_registry=lambda: registry,
            get_workflow_store=lambda: self.workflow_store,
        )

    async def asyncTearDown(self) -> None:
        await self.workflow_store.close()
        with psycopg.connect(self.url, autocommit=True) as conn:
            for table in ("workflow_step_events", "workflow_steps", "workflow_runs"):
                conn.execute(
                    f"DELETE FROM {table} WHERE workflow_id = %s", (CORTEX_BUILD_WORKFLOW_ID,)
                )

    async def test_engine_runs_collect_curate_write(self) -> None:
        await self._turn("t-1", created_at=1.0, message="I use metric")
        self.curator.output = {
            "profile": "Uses metric.",
            "upserts": [{"entry_id": None, "topic": "units", "content": "Uses metric", "sources": []}],
            "deletes": [],
        }
        from mash.workflows.engine import FORWARD_PIPELINE_STRATEGY, WorkflowExecutionContext
        from mash.workflows.runs import make_run_id
        from mash.workflows.store import WorkflowRunRecord

        run_id = make_run_id(self.RUNNER, CORTEX_BUILD_WORKFLOW_ID)
        await self.workflow_store.create_run(
            WorkflowRunRecord(
                run_id=run_id,
                workflow_id=CORTEX_BUILD_WORKFLOW_ID,
                status="queued",
                app_id="app-1",
                created_at=1.0,
            )
        )
        output = await FORWARD_PIPELINE_STRATEGY.run(
            WorkflowExecutionContext(
                host=self.engine_host,  # type: ignore[arg-type]
                workflow_id=CORTEX_BUILD_WORKFLOW_ID,
                steps=list(self.workflow.steps),
                run_id=run_id,
                workflow_input={},
                app_id="app-1",
            )
        )

        self.assertEqual(output["result"]["entries_written"], 1)
        self.assertEqual(self.curator.requests[0]["workflow_run_id"], run_id)
        steps = await self.workflow_store.get_run_steps(run_id)
        self.assertEqual([s.step_id for s in steps], ["collect", "curate", "write"])
        self.assertEqual((await self.store.load("app-1")).profile, "Uses metric.")


class CortexBuildSpecTests(unittest.TestCase):
    def test_curator_schema_is_strict(self) -> None:
        schema = serialize_structured_output(CuratorOutput)
        assert schema is not None
        self.assertEqual(set(schema["required"]), set(schema["properties"]))
        entry = schema["$defs"]["CuratedEntry"]
        self.assertEqual(set(entry["required"]), set(entry["properties"]))

    def test_builder_registers_cortex_agent_and_workflow_only_when_enabled(self) -> None:
        def build(enabled: bool):
            builder = HostBuilder().agent(build_spec(agent_id="assistant"))
            return (builder.enable_cortex() if enabled else builder).build()

        enabled, disabled = build(True), build(False)

        self.assertIn(CORTEX_AGENT_ID, enabled.list_agents())
        self.assertNotIn(CORTEX_AGENT_ID, disabled.list_agents())
        def workflow_ids(host):
            return {w.workflow_id for w in host.get_workflow_registry().list()}

        self.assertIn(CORTEX_BUILD_WORKFLOW_ID, workflow_ids(enabled))
        self.assertNotIn(CORTEX_BUILD_WORKFLOW_ID, workflow_ids(disabled))
        spec = enabled.get_registered_agent_spec(CORTEX_AGENT_ID)
        self.assertIs(spec.runtime_context.host, enabled)
        self.assertFalse(spec.enable_sandbox())

    def test_a_build_can_be_scheduled(self) -> None:
        host = HostBuilder().agent(build_spec(agent_id="assistant")).enable_cortex().build()
        last = host.get_workflow_registry().get(CORTEX_BUILD_WORKFLOW_ID).steps[-1]
        self.assertIn("notify", last.output.model_fields)


def _postgres_url() -> str:
    if psycopg is None:
        raise unittest.SkipTest("psycopg is not installed")
    url = os.environ.get(
        "MASH_REAL_DATABASE_URL", "postgresql://postgres:postgres@127.0.0.1:5432/mash"
    )
    try:
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute("SELECT 1")
    except Exception as exc:  # pragma: no cover - depends on local postgres
        raise unittest.SkipTest(f"Postgres unavailable: {exc}") from exc
    return url


class PostgresCortexBuildTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.url = _postgres_url()
        self.store = CortexStore(self.url)
        await self.store.open()
        self.app_id = f"cortex-{uuid.uuid4().hex}"

    async def asyncTearDown(self) -> None:
        await self.store.close()
        with psycopg.connect(self.url, autocommit=True) as conn:
            conn.execute("DELETE FROM cortex_app WHERE app_id = %s", (self.app_id,))
            conn.execute("DELETE FROM memory_turns WHERE app_id = %s", (self.app_id,))

    def _build(self, run_id: str, base_version: int, **overrides: Any) -> dict[str, Any]:
        build = dict(
            app_id=self.app_id, run_id=run_id, base_version=base_version,
            built_through=float(base_version + 1), profile=f"profile {run_id}",
            upserts=[], deletes=[],
            result={"app_id": self.app_id, "turns_covered": 1, "remaining": 0},
        )
        return {**build, **overrides}

    async def test_apply_build_is_a_versioned_idempotent_write(self) -> None:
        source = {"agent_id": "a", "session_id": "s", "trace_id": "t"}
        new_entry = [EntryChange(topic="work", content="Acme", sources=[source])]
        first = await self.store.apply_build(**self._build("run-1", 0, upserts=new_entry))
        self.assertEqual(first["entries_written"], 1)
        # A retry of the same run returns the stored result and writes nothing.
        self.assertEqual(
            await self.store.apply_build(**self._build("run-1", 0, upserts=new_entry)), first
        )

        with self.assertRaises(CortexConflictError):
            await self.store.apply_build(**self._build("run-2", 0))

        snapshot = await self.store.load(self.app_id)
        self.assertEqual((snapshot.version, snapshot.built_through), (1, 1.0))
        [entry] = snapshot.entries
        self.assertEqual((entry.content, entry.origin, entry.sources), ("Acme", "build", [source]))

        with psycopg.connect(self.url, autocommit=True) as conn:
            conn.execute(
                "UPDATE cortex_entry SET origin = 'app' WHERE entry_id = %s", (entry.entry_id,)
            )
        result = await self.store.apply_build(
            **self._build(
                "run-3",
                1,
                upserts=[EntryChange(entry_id=entry.entry_id, topic="work", content="Globex")],
                deletes=[entry.entry_id],
            )
        )
        self.assertEqual((result["entries_written"], result["entries_deleted"]), (0, 0))
        [pinned] = (await self.store.load(self.app_id)).entries
        self.assertEqual(pinned.content, "Acme")

    async def test_list_user_turns_skips_workflow_failed_and_other_users(self) -> None:
        from mash.memory.failed_turns import cancelled_turn_metadata, failed_turn_metadata
        from mash.memory.store import PostgresStore

        memory_store = PostgresStore(self.url)
        await memory_store.open()
        try:
            for trace, kwargs in (
                ("own", {}),
                ("wf", {"workflow_id": "wf"}),
                ("failed", {"metadata": failed_turn_metadata({"error": "boom"})}),
                ("cancelled", {"metadata": cancelled_turn_metadata()}),
                ("exit", {"metadata": {"source": "workflow"}}),
            ):
                await memory_store.append_entry(
                    trace_id=f"{self.app_id}-{trace}", session_id="s", agent_id="assistant",
                    user_message="hi", agent_response="yo", signals={}, context_tokens=0,
                    app_id=self.app_id, **kwargs,
                )
            turns = await memory_store.list_app_turns(self.app_id)
            self.assertEqual([t["trace_id"] for t in turns], [f"{self.app_id}-own"])
            self.assertEqual(await memory_store.count_app_turns(self.app_id), 1)
            later = await memory_store.list_app_turns(self.app_id, after=turns[0]["created_at"])
            self.assertEqual(later, [])
            now = turns[0]["created_at"]
            earlier = await memory_store.list_app_messages(self.app_id, through=now)
            self.assertEqual([m["user_message"] for m in earlier], ["hi"])
            self.assertEqual(
                await memory_store.list_app_messages(self.app_id, through=now - 1), []
            )
        finally:
            await memory_store.close()


if __name__ == "__main__":
    unittest.main()
