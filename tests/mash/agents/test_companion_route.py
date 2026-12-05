"""The companion routes each message with a classifier and stops.

All with a scripted classifier: no real model is called.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from typing import Any
from unittest.mock import patch

import httpx
from pydantic import BaseModel, Field

from mash.agents.companion import COMPANION_AGENT_ID
from mash.agents.companion.spec import _UnconfiguredLLM
from mash.agents.companion.classifier import (
    CLASSIFIER_PROMPT,
    COMPOSE_PROMPT,
    REPORT_PROMPT,
    SCHEDULE_PROMPT,
    WORKFLOW_INPUT_PROMPT,
)
from mash.runtime import HostBuilder
from mash.runtime.engine import route as route_module
from mash.runtime.engine.loop import RequestRun
from mash.runtime.events import RuntimeEventType
from mash.runtime.host.tokens import derive_agent_token
from mash.testing.agents import DEFAULT_LOCAL_SECRET
from mash.testing.runtime_fixtures import (
    RoutingLLMProvider,
    build_spec,
    metadata,
    patch_companion_llm,
)
from mash.workflows import CodeStep, StepContext, WorkflowSpec


class ImportIn(BaseModel):
    csv_path: str = Field(description="The CSV file to import.")
    dry_run: bool = False


class ImportOut(BaseModel):
    rows: int


def _import(inp: ImportIn, ctx: StepContext) -> ImportOut:
    return ImportOut(rows=len(inp.csv_path))


def _workflow() -> WorkflowSpec:
    return WorkflowSpec(
        workflow_id="import",
        input_model=ImportIn,
        steps=[CodeStep(step_id="load", run=_import, input=ImportIn, output=ImportOut)],
        metadata={"display_name": "Import", "description": "Imports a CSV of transactions."},
    )


class DigestIn(BaseModel):
    topic: str = "news"


class DigestOut(BaseModel):
    summary: str
    notify: bool


def _digest(inp: DigestIn, ctx: StepContext) -> DigestOut:
    return DigestOut(summary=f"three {inp.topic} items", notify=True)


def _digest_workflow() -> WorkflowSpec:
    return WorkflowSpec(
        workflow_id="digest",
        input_model=DigestIn,
        steps=[CodeStep(step_id="summarize", run=_digest, input=DigestIn, output=DigestOut)],
        metadata={"display_name": "Digest", "description": "Summarizes a topic."},
    )


class RouteTestCase(unittest.IsolatedAsyncioTestCase):
    async def _host(self, provider: RoutingLLMProvider, *, workflows: bool = False) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for target in (
            patch.dict(os.environ, {"MASH_DATA_DIR": tmp.name, "MASH_DATABASE_URL": ""}),
            patch_companion_llm(provider),
        ):
            target.start()
            self.addCleanup(target.stop)
        builder = (
            HostBuilder()
            .agent(build_spec(agent_id="builder", response_text="built it"), metadata=metadata())
            .agent(build_spec(agent_id="pilot", response_text="flew it"), metadata=metadata())
        )
        if workflows:
            builder = builder.workflow(_workflow()).workflow(_digest_workflow())
        self.host = builder.build()
        self.host.configure_runtime_database_url("postgresql://test/runtime")
        await self.host.start()
        self.addAsyncCleanup(self.host.close)
        self.provider = provider
        self.companion = self.host._agent_provider.agent_servers[COMPANION_AGENT_ID].runtime
        self.store = self.host.get_runtime_store()
        self.memory = self.companion.store

    async def _submit(
        self, message: str, session_id: str = "s-1", route_to: str | None = None
    ) -> str:
        accepted = await self.host.submit_request(
            message=message,
            session_id=session_id,
            app_id="app-1",
            policy_id="p-1",
            route_to=route_to,
        )
        return accepted["request_id"]

    async def _end(self, agent_id: str, request_id: str) -> dict[str, Any]:
        async for event in self.host.get_client(agent_id).stream_response(request_id, timeout=15):
            if event.get("event") in {"request.completed", "request.error", "request.cancelled"}:
                self.assertEqual(event["event"], "request.completed", event)
                return event["data"]
        self.fail("no end frame")

    async def _interaction(self, request_id: str) -> dict[str, Any]:
        for _ in range(500):
            events = await self.store.list_request_events(request_id)
            opened = [e for e in events if e.event_type == RuntimeEventType.INTERACTION_START.value]
            if opened:
                return dict(opened[-1].payload)
            await asyncio.sleep(0.01)
        self.fail("no interaction opened")

    async def _ended_run(self, run_id: str) -> Any:
        service = self.host.get_workflow_service()
        for _ in range(500):
            run = await service.get_run_by_id(run_id)
            if run.status in ("completed", "failed", "cancelled"):
                return run
            await asyncio.sleep(0.01)
        self.fail("the run never ended")

    async def _exit_event(self, run_id: str, session_id: str = "s-1") -> Any:
        events = self.host.get_event_service()
        for _ in range(500):
            record = await events.store.get_event(session_id, f"run:{run_id}:exit")
            if record is not None and record.status == "completed":
                return record
            await asyncio.sleep(0.01)
        self.fail("no exit event closed")

    async def _route(self, message: str, session_id: str = "s-1") -> tuple[str, dict[str, Any]]:
        request_id = await self._submit(message, session_id)
        data = await self._end(COMPANION_AGENT_ID, request_id)
        route = data["response"]["metadata"]["routed"]
        await self._end(route["agent_id"], route["request_id"])
        return request_id, route


class AgentRouteTests(RouteTestCase):
    async def test_an_agent_route_starts_that_agents_request_in_the_session(self) -> None:
        await self._host(RoutingLLMProvider("builder"))

        request_id, route = await self._route("build it")

        self.assertEqual(
            (route["agent_id"], route["picked_by"]), ("builder", "classifier")
        )
        self.assertEqual(route["request_id"], route_module.routed_request_id(request_id))
        identity = await self.store.get_request_identity(route["request_id"])
        self.assertEqual(
            (identity.agent_id, identity.session_id, identity.parent_request_id),
            ("builder", "s-1", request_id),
        )
        # One entry: the agent's, with the choice. The companion writes none.
        [entry] = await self.memory.read_entries("s-1")
        self.assertEqual(
            (entry["agent_id"], entry["user_message"], entry["agent_response"]),
            ("builder", "build it", "built it"),
        )
        self.assertEqual(entry["metadata"]["route"], {"choice": "builder", "picked_by": "classifier"})

    async def test_the_classifier_is_one_enum_call_over_the_board(self) -> None:
        await self._host(RoutingLLMProvider(lambda m: "pilot" if "fly" in m else "builder"))
        await self._route("build it")

        await self._route("fly it")

        self.assertEqual(len(self.provider.requests), 2)
        request = self.provider.requests[-1]
        self.assertEqual(request.system, CLASSIFIER_PROMPT)
        self.assertEqual(request.tools, [])
        schema = request.provider_options["structured_output"]
        self.assertEqual(
            schema["properties"]["route"]["enum"],
            ["builder", "pilot", "compose", "runs", "schedule", "about", "unclear"],
        )
        text = request.messages[0].content[0].data["text"]
        self.assertIn("- builder | Research: Research specialist", text)
        self.assertIn("BOARD\n[entry 1 · builder]\nUser: build it\nbuilder: built it", text)
        self.assertTrue(text.endswith("MESSAGE\nfly it"), text)
        entries = await self.memory.read_entries("s-1")
        self.assertEqual([e["agent_id"] for e in entries], ["builder", "pilot"])

    async def test_a_recovered_companion_request_does_not_classify_again(self) -> None:
        await self._host(RoutingLLMProvider("builder"))
        request_id, route = await self._route("build it")

        events = await self.store.list_request_events(request_id)
        start = next(e for e in events if e.event_type == RuntimeEventType.INVOKE_AGENT_START.value)
        rerun = RequestRun(
            self.companion,
            request_id=request_id,
            message="build it",
            session_id="s-1",
            request_metadata=dict(start.payload["request_metadata"]),
        )
        await rerun.run()

        self.assertEqual(len(self.provider.requests), 1)
        self.assertEqual(len(await self.memory.read_entries("s-1")), 1)
        again = await self.store.list_request_events(request_id)
        self.assertEqual(
            sum(e.event_type == RuntimeEventType.INVOKE_AGENT_END.value for e in again), 1
        )


class NamedAgentTests(RouteTestCase):
    async def test_a_named_agent_is_routed_to_with_no_model_call(self) -> None:
        await self._host(RoutingLLMProvider("builder"))

        request_id = await self._submit("fly it", route_to="pilot")
        data = await self._end(COMPANION_AGENT_ID, request_id)
        route = data["response"]["metadata"]["routed"]
        await self._end("pilot", route["request_id"])

        self.assertEqual((route["agent_id"], route["picked_by"]), ("pilot", "caller"))
        self.assertEqual(route["request_id"], route_module.routed_request_id(request_id))
        self.assertEqual(self.provider.requests, [])
        [entry] = await self.memory.read_entries("s-1")
        self.assertEqual(
            (entry["agent_id"], entry["user_message"], entry["agent_response"]),
            ("pilot", "fly it", "flew it"),
        )
        self.assertEqual(entry["metadata"]["route"], {"choice": "pilot", "picked_by": "caller"})

    async def test_the_next_message_is_classified_again(self) -> None:
        await self._host(RoutingLLMProvider("builder"))
        await self._end(COMPANION_AGENT_ID, await self._submit("fly it", route_to="pilot"))

        _, route = await self._route("and now?")

        self.assertEqual((route["agent_id"], route["picked_by"]), ("builder", "classifier"))
        self.assertEqual(len(self.provider.requests), 1)


class _CountingUnconfiguredLLM(_UnconfiguredLLM):
    def __init__(self) -> None:
        self.calls = 0

    async def send(self, request):
        self.calls += 1
        return await super().send(request)


class NoModelTests(RouteTestCase):
    async def test_without_a_provider_key_the_request_fails_on_the_first_call(self) -> None:
        provider = _CountingUnconfiguredLLM()
        await self._host(provider)  # type: ignore[arg-type]

        request_id = await self._submit("build it")
        loop = asyncio.get_running_loop()
        started = loop.time()
        async for event in self.host.get_client(COMPANION_AGENT_ID).stream_response(
            request_id, timeout=15
        ):
            if event.get("event") in {"request.completed", "request.error", "request.cancelled"}:
                break

        self.assertEqual(event["event"], "request.error")
        self.assertIn("the companion has no model", str(event["data"]["error"]))
        self.assertEqual(event["data"].get("error_code"), "model_not_configured")
        # Not retried: one call, and no backoff sleeps.
        self.assertEqual(provider.calls, 1)
        self.assertLess(loop.time() - started, 1.0)


class AnswersTests(RouteTestCase):
    async def test_about_answers_from_the_descriptions_with_no_more_calls(self) -> None:
        await self._host(RoutingLLMProvider("about"), workflows=True)

        data = await self._end(COMPANION_AGENT_ID, await self._submit("what can you do?"))

        text = data["response"]["text"]
        self.assertIn("- Research (builder): Research specialist", text)
        self.assertIn("- Import (import): Imports a CSV of transactions.", text)
        self.assertEqual(len(self.provider.requests), 1)
        self.assertEqual(await self.memory.read_entries("s-1"), [])

    async def test_unclear_asks_the_user_to_pick_an_agent(self) -> None:
        await self._host(RoutingLLMProvider("unclear"))
        request_id = await self._submit("hmm")

        opened = await self._interaction(request_id)
        self.assertEqual(opened["type"], "choice")
        self.assertEqual(opened["schema"]["options"], ["builder", "pilot"])
        await self.host.get_client(COMPANION_AGENT_ID).post_interaction(
            request_id, interaction_id=opened["interaction_id"], response=["pilot"]
        )
        data = await self._end(COMPANION_AGENT_ID, request_id)
        route = data["response"]["metadata"]["routed"]
        await self._end("pilot", route["request_id"])

        self.assertEqual((route["agent_id"], route["picked_by"]), ("pilot", "user"))
        [entry] = await self.memory.read_entries("s-1")
        self.assertEqual(entry["metadata"]["route"], {"choice": "pilot", "picked_by": "user"})


class WorkflowRouteTests(RouteTestCase):
    async def test_a_workflow_route_starts_the_run_and_its_exit_comes_back(self) -> None:
        await self._host(
            RoutingLLMProvider(
                "import",
                workflow_input={"csv_path": None, "dry_run": True},
                report="Imported 12 rows from /data/cc.csv.",
            ),
            workflows=True,
        )
        request_id = await self._submit("import my statement")

        opened = await self._interaction(request_id)
        self.assertEqual(opened["type"], "info")
        self.assertEqual(opened["prompt"], "To run Import I need csv_path: The CSV file to import.")
        await self.host.get_client(COMPANION_AGENT_ID).post_interaction(
            request_id, interaction_id=opened["interaction_id"], response="/data/cc.csv"
        )
        data = await self._end(COMPANION_AGENT_ID, request_id)

        input_call = self.provider.requests[1]
        self.assertEqual(input_call.system, WORKFLOW_INPUT_PROMPT)
        text = data["response"]["text"]
        run_id = data["response"]["metadata"]["workflow_run"]["run_id"]
        self.assertIn(f"Started Import (import) as run {run_id}.", text)
        self.assertIn('"csv_path": "/data/cc.csv"', text)
        # The run reports to the conversation that started it.
        run = await self._ended_run(run_id)
        self.assertEqual(run.status, "completed")
        self.assertEqual((run.origin_session_id, run.app_id, run.policy_id), ("s-1", "app-1", "p-1"))
        exit_event = await self._exit_event(run_id)
        self.assertEqual(exit_event.source, "workflow")
        # The companion reports on the exit, with no classifier call.
        self.assertEqual(exit_event.response["text"], "Imported 12 rows from /data/cc.csv.")
        [report_call] = [r for r in self.provider.requests if r.system == REPORT_PROMPT]
        report_text = report_call.messages[0].content[0].data["text"]
        self.assertIn(f"Started Import (import) as run {run_id}.", report_text)
        self.assertIn('Input: {"csv_path": "/data/cc.csv", "dry_run": true}', report_text)
        self.assertIn("Status: completed", report_text)
        self.assertIn("Schedule: none, the run went once", report_text)
        self.assertIn('"rows": 12', report_text)
        self.assertEqual(
            [r.system for r in self.provider.requests].count(CLASSIFIER_PROMPT), 1
        )
        entries = await self.memory.read_entries("s-1")
        self.assertEqual([e["agent_id"] for e in entries], [COMPANION_AGENT_ID, COMPANION_AGENT_ID])
        started, reported = entries
        self.assertEqual(started["agent_response"], text)
        self.assertEqual(started["metadata"]["type"], "workflow_result")
        self.assertEqual(reported["metadata"]["type"], "workflow_report")
        self.assertEqual(reported["metadata"]["source"], "workflow")
        self.assertEqual(reported["metadata"]["run_id"], run_id)
        self.assertIn('"rows": 12', reported["user_message"])
        self.assertEqual(reported["agent_response"], "Imported 12 rows from /data/cc.csv.")

    async def test_a_run_started_outside_the_companion_is_reported_from_its_exit(self) -> None:
        # A run the CLI started names this session but left no start entry.
        await self._host(RoutingLLMProvider("builder", report="It loaded 12 rows."), workflows=True)
        started = await self.host.get_workflow_service().start_run(
            "import",
            workflow_input={"csv_path": "/x.csv"},
            origin_session_id="s-1",
            app_id="app-1",
            policy_id="p-1",
        )

        exit_event = await self._exit_event(started.run_id)

        self.assertEqual(exit_event.response["text"], "It loaded 12 rows.")
        [report_call] = [r for r in self.provider.requests if r.system == REPORT_PROMPT]
        report_text = report_call.messages[0].content[0].data["text"]
        self.assertIn("(no entries yet)", report_text)
        self.assertIn("Workflow: Import (import)", report_text)
        self.assertNotIn(CLASSIFIER_PROMPT, [r.system for r in self.provider.requests])
        [entry] = await self.memory.read_entries("s-1")
        self.assertEqual(entry["metadata"]["type"], "workflow_report")

    async def test_a_refused_input_is_the_answer_and_nothing_starts(self) -> None:
        await self._host(
            RoutingLLMProvider("import", workflow_input={"csv_path": 5, "dry_run": "nope"}),
            workflows=True,
        )

        data = await self._end(COMPANION_AGENT_ID, await self._submit("import it"))

        self.assertIn("I could not start Import (import):", data["response"]["text"])
        self.assertEqual(await self.memory.read_entries("s-1"), [])


_COMPOSED = {
    "name": "Statement Import",
    "steps": [
        {
            "kind": "code",
            "step_id": "load",
            "agent_id": "",
            "code_ref": "import/load",
            "instruction": "",
            "code": "",
            "input_schema": "",
            "output_schema": "",
        }
    ],
    "input_schema": json.dumps(
        {
            "type": "object",
            "properties": {"csv_path": {"type": "string", "description": "The CSV file."}},
            "required": ["csv_path"],
        }
    ),
    "input": json.dumps({"csv_path": None}),
    "cron": None,
    "until_in_seconds": None,
    "run_now": False,
    "max_attempts": 2,
}

_COMPOSED_SCHEDULE = {
    "name": "Morning Digest",
    "steps": [
        {
            "kind": "code",
            "step_id": "summarize",
            "agent_id": "",
            "code_ref": "digest/summarize",
            "instruction": "",
            "code": "",
            "input_schema": "",
            "output_schema": "",
        }
    ],
    "input_schema": "",
    "input": json.dumps({"topic": "tech"}),
    "cron": "0 7 * * *",
    "until_in_seconds": None,
    "run_now": True,
    "max_attempts": 1,
}


class ComposeRouteTests(RouteTestCase):
    async def test_compose_writes_a_workflow_asks_for_input_and_starts_it(self) -> None:
        await self._host(
            RoutingLLMProvider("compose", compose=[_COMPOSED]),
            workflows=True,
        )
        request_id = await self._submit("load my statement every so often")

        opened = await self._interaction(request_id)
        self.assertEqual(opened["prompt"], "To run this I need csv_path: The CSV file.")
        await self.host.get_client(COMPANION_AGENT_ID).post_interaction(
            request_id, interaction_id=opened["interaction_id"], response="/data/a.csv"
        )
        data = await self._end(COMPANION_AGENT_ID, request_id)

        compose_call = self.provider.requests[1]
        self.assertEqual(compose_call.system, COMPOSE_PROMPT)
        self.assertIn("- import/load: input", compose_call.messages[0].content[0].data["text"])
        run_id = data["response"]["metadata"]["workflow_run"]["run_id"]
        self.assertIn("Started composed-statement-import", data["response"]["text"])
        run = await self._ended_run(run_id)
        self.assertEqual(run.workflow_id, "composed-statement-import")
        self.assertEqual((run.status, run.max_attempts), ("completed", 2))
        self.assertEqual(run.result, {"rows": 11})
        await self._exit_event(run_id)

    async def test_compose_schedules_a_workflow_whose_runs_report_back(self) -> None:
        await self._host(
            RoutingLLMProvider(
                "compose", compose=[_COMPOSED_SCHEDULE], report="Three tech items today."
            ),
            workflows=True,
        )

        data = await self._end(
            COMPANION_AGENT_ID, await self._submit("send me a tech digest every morning at 7 UTC")
        )

        text = data["response"]["text"]
        schedule_id = data["response"]["metadata"]["workflow_run"]["schedule_id"]
        self.assertIn(f"Scheduled composed-morning-digest (composed-morning-digest) as {schedule_id}.", text)
        self.assertIn("cron `0 7 * * *` (UTC)", text)
        schedule = await self.host.get_workflow_service().get_schedule(schedule_id)
        self.assertEqual((schedule.cron, schedule.until, schedule.status), ("0 7 * * *", None, "active"))
        self.assertEqual((schedule.origin_session_id, schedule.app_id), ("s-1", "app-1"))
        # run_now started the first run; its notify brings a report back.
        run_id = schedule.runs[0].run_id
        run = await self._ended_run(run_id)
        self.assertEqual(run.result, {"summary": "three tech items", "notify": True})
        exit_event = await self._exit_event(run_id)
        self.assertEqual(exit_event.response["text"], "Three tech items today.")
        [report_call] = [r for r in self.provider.requests if r.system == REPORT_PROMPT]
        report_text = report_call.messages[0].content[0].data["text"]
        self.assertIn(f"Schedule: {schedule_id}, cron `0 7 * * *` UTC, status active", report_text)
        self.assertIn("next run", report_text)
        entries = await self.memory.read_entries("s-1")
        self.assertEqual(entries[0]["metadata"]["schedule_id"], schedule_id)
        self.assertEqual(entries[-1]["metadata"]["schedule_id"], schedule_id)

    async def test_a_refused_workflow_is_retried_once_with_its_error(self) -> None:
        broken = {**_COMPOSED, "steps": [{**_COMPOSED["steps"][0], "code_ref": ""}]}
        await self._host(
            RoutingLLMProvider("compose", compose=[broken, broken]), workflows=True
        )

        data = await self._end(COMPANION_AGENT_ID, await self._submit("do the thing"))

        self.assertIn("I couldn't build a workflow for that:", data["response"]["text"])
        self.assertIn("names no registered code step", data["response"]["text"])
        retry = self.provider.requests[2]
        self.assertIn("YOUR LAST WORKFLOW WAS REFUSED", retry.messages[0].content[0].data["text"])
        self.assertEqual(len(self.provider.requests), 3)


class RunsRouteTests(RouteTestCase):
    async def test_runs_lists_this_conversations_runs_with_no_model_call(self) -> None:
        await self._host(
            RoutingLLMProvider(lambda m: "runs" if "runs" in m else "builder"), workflows=True
        )
        started = await self.host.get_workflow_service().start_run(
            "import",
            workflow_input={"csv_path": "/x.csv"},
            origin_session_id="s-1",
            app_id="app-1",
            policy_id="p-1",
        )

        schedule = await self.host.get_workflow_service().create_schedule(
            "digest",
            cron="0 7 * * *",
            origin_session_id="s-1",
            app_id="app-1",
            policy_id="p-1",
        )

        data = await self._end(COMPANION_AGENT_ID, await self._submit("how are my runs?"))

        text = data["response"]["text"]
        self.assertIn(f"- import ({started.run_id}):", text)
        self.assertIn(f"- digest ({schedule.schedule_id}): active, cron `0 7 * * *` UTC", text)
        # One call for the message, the classifier's; the run's own exit event
        # makes the report call.
        asked = [r for r in self.provider.requests if self.provider.message_of(r) == "how are my runs?"]
        self.assertEqual(len(asked), 1)


def _change(action: str, **fields: Any) -> Any:
    """A schedule call's answer: ``action`` on the first open schedule."""
    output = {
        "action": action, "cron": None, "end": "keep", "until_in_seconds": None,
        "input": "", "max_attempts": None, "reply": "",
    }
    output.update(fields)
    return lambda ids: {**output, "schedule_id": ids[0] if ids else ""}


class ScheduleRouteTests(RouteTestCase):
    async def _schedule(self, session_id: str = "s-1") -> Any:
        return await self.host.get_workflow_service().create_schedule(
            "digest", cron="0 7 * * *", workflow_input={"topic": "tech"},
            origin_session_id=session_id, app_id="app-1", policy_id="p-1",
        )

    async def test_the_companion_edits_a_schedule_and_writes_an_entry(self) -> None:
        await self._host(
            RoutingLLMProvider(
                "schedule",
                schedule=_change(
                    "edit", cron="30 8 * * *", end="set", until_in_seconds=7 * 86400,
                    input='{"topic": "art"}',
                ),
            ),
            workflows=True,
        )
        schedule = await self._schedule()
        await self._schedule(session_id="s-2")

        data = await self._end(
            COMPANION_AGENT_ID, await self._submit("make it 8:30 about art for a week")
        )

        text = data["response"]["text"]
        self.assertIn(f"Changed digest ({schedule.schedule_id}).", text)
        self.assertIn("cron `30 8 * * *` (UTC) until", text)
        changed = await self.host.get_workflow_service().get_schedule(schedule.schedule_id)
        self.assertEqual((changed.cron, changed.workflow_input), ("30 8 * * *", {"topic": "art"}))
        self.assertGreater(changed.until, changed.created_at + 6 * 86400)
        # The call saw only this conversation's open schedule.
        call = self.provider.requests[-1]
        self.assertEqual(call.system, SCHEDULE_PROMPT)
        enum = call.provider_options["structured_output"]["properties"]["schedule_id"]["enum"]
        self.assertEqual(enum, [schedule.schedule_id, ""])
        [entry] = await self.memory.read_entries("s-1")
        self.assertEqual(entry["agent_response"], text)
        self.assertEqual(entry["metadata"]["workflow_schedule"]["action"], "edit")

    async def test_the_companion_pauses_resumes_and_cancels(self) -> None:
        actions = iter(["pause", "resume", "cancel"])
        await self._host(
            RoutingLLMProvider("schedule", schedule=lambda ids: _change(next(actions))(ids)),
            workflows=True,
        )
        schedule = await self._schedule()
        service = self.host.get_workflow_service()

        paused = await self._end(COMPANION_AGENT_ID, await self._submit("pause the digest"))
        self.assertIn("Paused digest", paused["response"]["text"])
        self.assertEqual((await service.get_schedule(schedule.schedule_id)).status, "paused")
        resumed = await self._end(COMPANION_AGENT_ID, await self._submit("resume it"))
        self.assertIn("Resumed digest", resumed["response"]["text"])
        self.assertEqual((await service.get_schedule(schedule.schedule_id)).status, "active")
        cancelled = await self._end(COMPANION_AGENT_ID, await self._submit("stop it for good"))
        self.assertIn("Cancelled digest", cancelled["response"]["text"])
        self.assertEqual((await service.get_schedule(schedule.schedule_id)).status, "ended")

        # With nothing open, only the classifier is called.
        none = await self._end(COMPANION_AGENT_ID, await self._submit("pause it"))
        self.assertIn("no open workflow schedules", none["response"]["text"])
        asked = [r for r in self.provider.requests if self.provider.message_of(r) == "pause it"]
        self.assertEqual(len(asked), 1)

    async def test_a_refused_edit_is_answered_and_changes_nothing(self) -> None:
        await self._host(
            RoutingLLMProvider("schedule", schedule=_change("edit", cron="*/10 * * * *")),
            workflows=True,
        )
        schedule = await self._schedule()

        data = await self._end(COMPANION_AGENT_ID, await self._submit("every ten minutes"))

        self.assertIn("I didn't change the schedule:", data["response"]["text"])
        self.assertIn("needs an until", data["response"]["text"])
        unchanged = await self.host.get_workflow_service().get_schedule(schedule.schedule_id)
        self.assertEqual(unchanged.cron, "0 7 * * *")
        self.assertEqual(await self.memory.read_entries("s-1"), [])

    async def test_an_unclear_change_asks_instead(self) -> None:
        await self._host(
            RoutingLLMProvider(
                "schedule", schedule=_change("none", reply="Which schedule, the digest?")
            ),
            workflows=True,
        )
        await self._schedule()

        data = await self._end(COMPANION_AGENT_ID, await self._submit("change it"))

        self.assertEqual(data["response"]["text"], "Which schedule, the digest?")


class RelayTests(RouteTestCase):
    async def test_only_the_companion_routes_and_only_into_its_own_session(self) -> None:
        await self._host(RoutingLLMProvider("builder"))
        request_id, _ = await self._route("build it")
        relay_url = await self.host._agent_provider._ensure_relay()

        async def submit(caller: str, session_id: str) -> int:
            token = derive_agent_token(DEFAULT_LOCAL_SECRET, caller)
            parent = {
                "kind": "conversation",
                "request_id": request_id,
                "agent_id": caller,
                "session_id": "s-1",
                "started_by": caller,
                "parent_request_id": request_id,
            }
            async with httpx.AsyncClient(base_url=f"{relay_url}/h2a") as http:
                response = await http.post(
                    "/agent/pilot/request",
                    json={"message": "x", "session_id": session_id, "parent": parent},
                    headers={"Authorization": f"Bearer {token}"},
                )
            return response.status_code

        self.assertEqual(await submit("builder", "s-1"), 403)
        self.assertEqual(await submit(COMPANION_AGENT_ID, "elsewhere"), 403)

    async def test_a_routed_agent_lists_and_cancels_only_its_sessions_runs(self) -> None:
        await self._host(RoutingLLMProvider("builder"), workflows=True)
        _, route = await self._route("build it")
        service = self.host.get_workflow_service()
        mine = await service.start_run(
            "import", workflow_input={"csv_path": "/a"}, origin_session_id="s-1",
            app_id="app-1", policy_id="p-1",
        )
        other = await service.start_run(
            "import", workflow_input={"csv_path": "/b"}, origin_session_id="s-2",
            app_id="app-1", policy_id="p-1",
        )
        relay_url = await self.host._agent_provider._ensure_relay()
        headers = {"Authorization": f"Bearer {derive_agent_token(DEFAULT_LOCAL_SECRET, 'builder')}"}
        async with httpx.AsyncClient(base_url=f"{relay_url}/h2a", headers=headers) as http:
            listed = await http.get("/runs", params={"parent_request_id": route["request_id"]})
            refused = await http.post(
                f"/runs/{other.run_id}/cancel",
                json={"parent": {"request_id": route["request_id"]}},
            )
            composed = await http.post(
                "/workflow-runs",
                json={"parent": {"request_id": route["request_id"]}, "definition": {}},
            )

        self.assertEqual([r["run_id"] for r in listed.json()["runs"]], [mine.run_id])
        self.assertEqual(refused.status_code, 404)
        # Only the companion composes.
        self.assertEqual(composed.status_code, 403)

    async def test_a_routed_agent_lists_and_pauses_only_its_sessions_schedules(self) -> None:
        await self._host(RoutingLLMProvider("builder"), workflows=True)
        _, route = await self._route("build it")
        service = self.host.get_workflow_service()
        identity = {"app_id": "app-1", "policy_id": "p-1"}
        mine = await service.create_schedule(
            "digest", cron="0 7 * * *", origin_session_id="s-1", **identity
        )
        other = await service.create_schedule(
            "digest", cron="0 7 * * *", origin_session_id="s-2", **identity
        )
        relay_url = await self.host._agent_provider._ensure_relay()
        headers = {"Authorization": f"Bearer {derive_agent_token(DEFAULT_LOCAL_SECRET, 'builder')}"}
        parent = {"parent": {"request_id": route["request_id"]}}
        async with httpx.AsyncClient(base_url=f"{relay_url}/h2a", headers=headers) as http:
            listed = await http.get("/schedules", params={"parent_request_id": route["request_id"]})
            paused = await http.post(f"/schedules/{mine.schedule_id}/pause", json=parent)
            refused = await http.post(f"/schedules/{other.schedule_id}/cancel", json=parent)
            unknown = await http.post(f"/schedules/{mine.schedule_id}/explode", json=parent)
            edited = await http.post(
                f"/schedules/{mine.schedule_id}/edit",
                json={**parent, "cron": "0 9 * * *", "input": {"topic": "art"}},
            )
            refused_edit = await http.post(
                f"/schedules/{other.schedule_id}/edit", json={**parent, "cron": "0 9 * * *"}
            )
            bad_field = await http.post(
                f"/schedules/{mine.schedule_id}/edit", json={**parent, "every": 600}
            )
            composed = await http.post(
                "/workflow-schedules", json={**parent, "definition": {}, "cron": "0 7 * * *"}
            )

        self.assertEqual(
            [s["schedule_id"] for s in listed.json()["schedules"]], [mine.schedule_id]
        )
        self.assertEqual((paused.status_code, paused.json()["status"]), (200, "paused"))
        self.assertEqual(refused.status_code, 404)
        self.assertEqual(unknown.status_code, 404)
        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertEqual(
            (edited.json()["cron"], edited.json()["workflow_input"]), ("0 9 * * *", {"topic": "art"})
        )
        self.assertEqual((refused_edit.status_code, bad_field.status_code), (404, 400))
        other_now = await service.get_schedule(other.schedule_id)
        self.assertEqual((other_now.status, other_now.cron), ("active", "0 7 * * *"))
        self.assertEqual(composed.status_code, 403)


if __name__ == "__main__":
    unittest.main()
