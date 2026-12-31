"""The companion routes or answers each message with one structured output call.

All with a scripted model: no real model is called.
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

from mash.agents.companion import (
    COMPANION_AGENT_ID,
    Answer,
    CompanionSpec,
    DecideContext,
    Route,
)
from mash.agents.companion.routing import INSTRUCTIONS, OUTPUT_INSTRUCTIONS
from mash.agents.companion.spec import _UnconfiguredLLM
from mash.agents.cortex import CortexReader, CortexSettings, CortexStore
from mash.agents.workflow_manager import WORKFLOW_MANAGER_AGENT_ID
from mash.core.config import AgentConfig
from mash.core.context import ToolCall
from mash.core.llm import LLMProvider
from mash.core.llm.types import LLMContentBlock, LLMRequest, LLMResponse, LLMTokenUsage
from mash.runtime import AgentMetadata, HostBuilder
from mash.runtime.engine import route as route_module
from mash.runtime.engine.loop import RequestRun
from mash.runtime.events import RuntimeEventType
from mash.runtime.host.tokens import derive_agent_token
from mash.testing.agents import DEFAULT_LOCAL_SECRET
from mash.testing.runtime_fixtures import (
    RoutingLLMProvider,
    build_spec,
    patch_companion_llm,
    patch_workflow_manager_llm,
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


class ScriptedManagerLLM(LLMProvider):
    """The workflow manager's model in tests.

    ``plan(message, results)`` returns the next step of a turn: a tool call
    ``("tool", name, arguments)`` or a reply ``("text", text)``. ``message`` is
    the turn's message and ``results`` the tool results the turn has had so
    far, in order.
    """

    def __init__(self, plan) -> None:
        self._plan = plan
        self.requests: list[LLMRequest] = []
        self.calls = 0

    @property
    def model(self) -> str:
        return "test-model"

    @staticmethod
    def turn(request: LLMRequest) -> tuple[str, list[str]]:
        """The turn's message and its tool results so far."""
        start = 0
        for index, message in enumerate(request.messages):
            kinds = {block.type for block in message.content}
            if message.role == "user" and "text" in kinds and "tool_result" not in kinds:
                start = index
        message = "".join(
            block.data.get("text", "")
            for block in request.messages[start].content
            if block.type == "text"
        )
        results = [
            str(block.data.get("content"))
            for item in request.messages[start + 1:]
            for block in item.content
            if block.type == "tool_result"
        ]
        return message, results

    async def send(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        self.calls += 1
        message, results = self.turn(request)
        step = self._plan(message, results)
        usage = LLMTokenUsage(input_tokens=3, output_tokens=1, total_tokens=4)
        if step[0] == "tool":
            call_id = f"call-{self.calls}"
            return LLMResponse(
                thought_summary="",
                text="",
                tool_calls=[ToolCall(id=call_id, name=step[1], arguments=step[2])],
                content_blocks=[
                    LLMContentBlock.tool_call(tool_call_id=call_id, name=step[1], arguments=step[2])
                ],
                stop_reason="tool_call",
                usage=usage,
            )
        return LLMResponse(
            thought_summary="",
            text=step[1],
            tool_calls=[],
            content_blocks=[LLMContentBlock.text(step[1])],
            stop_reason="end_turn",
            usage=usage,
        )

    def set_event_logger(self, logger, agent_id: str) -> None:
        del logger, agent_id


class RouteTestCase(unittest.IsolatedAsyncioTestCase):
    async def _host(
        self,
        provider: LLMProvider,
        *,
        workflows: bool = False,
        manager: LLMProvider | None = None,
        companion: CompanionSpec | None = None,
        builder_metadata: AgentMetadata | None = None,
        pilot_metadata: AgentMetadata | None = None,
    ) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        targets = [
            patch.dict(os.environ, {"MASH_DATA_DIR": tmp.name, "MASH_DATABASE_URL": ""}),
            patch_companion_llm(provider),
        ]
        if manager is not None:
            targets.append(patch_workflow_manager_llm(manager))
        for target in targets:
            target.start()
            self.addCleanup(target.stop)
        builder = (
            HostBuilder()
            .agent(
                build_spec(
                    agent_id="builder", response_text="built it", agent_metadata=builder_metadata
                )
            )
            .agent(
                build_spec(agent_id="pilot", response_text="flew it", agent_metadata=pilot_metadata)
            )
        )
        if companion is not None:
            builder = builder.companion(companion)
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

    async def _route(
        self, message: str, session_id: str = "s-1", **kw: Any
    ) -> tuple[str, dict[str, Any], dict[str, Any]]:
        """Submit ``message``; the companion's request id, its route and the routed end."""
        request_id = await self._submit(message, session_id, **kw)
        data = await self._end(COMPANION_AGENT_ID, request_id)
        route = data["response"]["metadata"]["routed"]
        routed = await self._end(route["agent_id"], route["request_id"])
        return request_id, route, routed

    async def _ended_run(self, run_id: str) -> Any:
        service = self.host.get_workflow_service()
        for _ in range(500):
            run = await service.get_run_by_id(run_id)
            if run.status in ("completed", "failed", "cancelled"):
                return run
            await asyncio.sleep(0.01)
        self.fail("the run never ended")

    async def _closed_event(self, event_id: str, session_id: str = "s-1") -> Any:
        events = self.host.get_event_service()
        for _ in range(500):
            record = await events.store.get_event(session_id, event_id)
            if record is not None and record.status in ("completed", "failed"):
                return record
            await asyncio.sleep(0.01)
        self.fail(f"event {event_id} never closed")


class AgentRouteTests(RouteTestCase):
    async def test_an_agent_route_hands_the_message_to_that_agent_in_the_session(self) -> None:
        await self._host(RoutingLLMProvider("builder"))

        request_id, route, routed = await self._route("build it")

        self.assertEqual((route["agent_id"], route["picked_by"]), ("builder", "companion"))
        self.assertEqual(route["request_id"], route_module.routed_request_id(request_id))
        self.assertEqual(routed["response"]["text"], "built it")
        identity = await self.store.get_request_identity(route["request_id"])
        self.assertEqual(
            (identity.agent_id, identity.session_id, identity.parent_request_id),
            ("builder", "s-1", request_id),
        )
        # One entry, the agent's, with the choice: the companion writes none.
        [entry] = await self.memory.read_entries("s-1")
        self.assertEqual(
            (entry["agent_id"], entry["user_message"], entry["agent_response"]),
            ("builder", "build it", "built it"),
        )
        self.assertEqual(
            entry["metadata"]["route"],
            {"choice": "builder", "picked_by": "companion", "final": True},
        )

    async def test_the_call_is_the_host_prompt_then_the_board_then_the_message(self) -> None:
        await self._host(
            RoutingLLMProvider(lambda m: "pilot" if "fly" in m else "builder"), workflows=True
        )
        await self._route("build it")

        await self._route("fly it")

        self.assertEqual(len(self.provider.requests), 2)
        first, second = self.provider.requests
        # The system prompt: the instructions, then the agents, with the
        # workflows under the workflow manager.
        self.assertTrue(second.system.startswith(INSTRUCTIONS.rstrip()))
        self.assertIn("AGENTS\n- builder | Research: Research specialist", second.system)
        self.assertIn(f"- {WORKFLOW_MANAGER_AGENT_ID} | Workflow manager:", second.system)
        self.assertIn(
            "  Workflows it runs:\n  - import | Import: Imports a CSV of transactions.",
            second.system,
        )
        self.assertEqual(second.tools, [])
        schema = second.provider_options["structured_output"]
        self.assertEqual(
            schema["properties"]["route"]["enum"],
            ["builder", "pilot", WORKFLOW_MANAGER_AGENT_ID, "companion"],
        )
        self.assertEqual(schema["required"], ["route", "task", "final", "answer"])
        # The board as messages, then the new message.
        self.assertEqual(
            [(m.role, m.content[0].data["text"]) for m in second.messages],
            [("user", "[entry 1 · builder]\nbuild it"), ("assistant", "built it"), ("user", "fly it")],
        )
        # The previous call's input starts this one's.
        self.assertEqual(first.system, second.system)
        self.assertEqual(
            [(m.role, m.content[0].data["text"]) for m in first.messages], [("user", "build it")]
        )

    async def test_every_conversation_on_the_host_gets_the_same_system_prompt(self) -> None:
        await self._host(RoutingLLMProvider("builder"), workflows=True)
        await self._route("build it", "s-1")
        await self._route("build that", "s-2")

        first, second = self.provider.requests
        self.assertEqual(first.system, second.system)
        self.assertEqual(
            first.provider_options["structured_output"], second.provider_options["structured_output"]
        )

    async def test_a_recovered_companion_request_does_not_call_again(self) -> None:
        await self._host(RoutingLLMProvider("builder"))
        request_id, _, _ = await self._route("build it")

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

        request_id, route, _ = await self._route("fly it", route_to="pilot")

        self.assertEqual((route["agent_id"], route["picked_by"]), ("pilot", "caller"))
        self.assertEqual(route["request_id"], route_module.routed_request_id(request_id))
        self.assertEqual(self.provider.requests, [])
        types = {e.event_type for e in await self.store.list_request_events(request_id)}
        self.assertNotIn(RuntimeEventType.CHAT_END.value, types)
        self.assertNotIn(RuntimeEventType.CONTEXT_LOAD_END.value, types)
        [entry] = await self.memory.read_entries("s-1")
        self.assertEqual(
            (entry["agent_id"], entry["user_message"], entry["agent_response"]),
            ("pilot", "fly it", "flew it"),
        )
        self.assertEqual(
            entry["metadata"]["route"],
            {"choice": "pilot", "picked_by": "caller", "final": True},
        )

    async def test_the_workflow_manager_can_be_named(self) -> None:
        manager = ScriptedManagerLLM(lambda message, results: ("text", "Nothing is running."))
        await self._host(RoutingLLMProvider("builder"), manager=manager)

        _, route, routed = await self._route(
            "anything running?", route_to=WORKFLOW_MANAGER_AGENT_ID
        )

        self.assertEqual(route["agent_id"], WORKFLOW_MANAGER_AGENT_ID)
        self.assertEqual(routed["response"]["text"], "Nothing is running.")
        self.assertEqual(self.provider.requests, [])

    async def test_the_next_message_goes_through_the_call_again(self) -> None:
        await self._host(RoutingLLMProvider("builder"))
        await self._route("fly it", route_to="pilot")

        _, route, _ = await self._route("and now?")

        self.assertEqual((route["agent_id"], route["picked_by"]), ("builder", "companion"))
        self.assertEqual(len(self.provider.requests), 1)


class AnswerTests(RouteTestCase):
    async def test_an_answer_is_the_companions_entry_and_its_reply(self) -> None:
        await self._host(RoutingLLMProvider("companion", answer="Hi! What can I do for you?"))

        request_id = await self._submit("sup")
        data = await self._end(COMPANION_AGENT_ID, request_id)

        self.assertEqual(data["response"]["text"], "Hi! What can I do for you?")
        self.assertNotIn("routed", data["response"]["metadata"])
        self.assertEqual(await self.store.list_child_requests(request_id), [])
        [entry] = await self.memory.read_entries("s-1")
        self.assertEqual(
            (entry["agent_id"], entry["user_message"], entry["agent_response"]),
            (COMPANION_AGENT_ID, "sup", "Hi! What can I do for you?"),
        )

    async def test_the_next_turn_reads_the_answer_as_the_companions(self) -> None:
        await self._host(
            RoutingLLMProvider(lambda m: "companion" if m == "sup" else "builder", answer="Hi!")
        )
        await self._end(COMPANION_AGENT_ID, await self._submit("sup"))

        await self._route("build it")

        self.assertEqual(
            [(m.role, m.content[0].data["text"]) for m in self.provider.requests[-1].messages],
            [
                ("user", f"[entry 1 · {COMPANION_AGENT_ID}]\nsup"),
                ("assistant", "Hi!"),
                ("user", "build it"),
            ],
        )


class AppMemoryTests(RouteTestCase):
    async def _cortex_host(self, profiles: dict[str, str], **kw: Any) -> None:
        await self._host(RoutingLLMProvider("companion", answer="Metric."), **kw)
        store = CortexStore("postgresql://test/runtime")
        store._mem.profiles.update(profiles)
        self.companion.enable_cortex(CortexReader(store, CortexSettings()))

    async def test_the_apps_profile_ends_the_system_prompt(self) -> None:
        await self._cortex_host({"app-1": "Prefers metric units.", "app-2": "Not this one."})

        await self._end(COMPANION_AGENT_ID, await self._submit("what do you know about me?"))

        [request] = self.provider.requests
        host_prompt, _, memory = request.system.partition("\n\nAPP MEMORY\n")
        self.assertTrue(host_prompt.startswith(INSTRUCTIONS.rstrip()))
        self.assertIn("  Workflows it runs:", host_prompt)
        self.assertTrue(memory.endswith("Prefers metric units."))
        self.assertNotIn("search_cortex", request.system)
        self.assertNotIn("Not this one.", request.system)

    async def test_an_app_with_no_profile_gets_the_host_prompt(self) -> None:
        await self._cortex_host({"app-2": "Not this one."})

        await self._end(COMPANION_AGENT_ID, await self._submit("hi"))

        self.assertNotIn("\nAPP MEMORY\n", self.provider.requests[0].system)

    async def test_a_custom_decide_gets_the_profile(self) -> None:
        companion = _RuleCompanion()
        await self._cortex_host({"app-1": "Prefers metric units."}, companion=companion)

        await self._end(COMPANION_AGENT_ID, await self._submit("hi"))

        self.assertIn("Prefers metric units.", companion.contexts[0].system_prompt)


def _hidden(display_name: str = "Pilot") -> AgentMetadata:
    return AgentMetadata(
        display_name=display_name,
        description="Flies things.",
        capabilities=["flying"],
        usage_guidance="Only when named.",
        companion_visible=False,
    )


class _RuleCompanion(CompanionSpec):
    """Routes by a rule with no model call; answers greetings itself."""

    def __init__(self, route: str = "builder") -> None:
        self.route = route
        self.contexts: list[DecideContext] = []

    def instructions(self) -> str:
        return "You route for the rule host."

    def compaction_prompt(self) -> str:
        return "Summarize the rule host's board."

    async def decide(self, ctx: DecideContext) -> Route | Answer:
        self.contexts.append(ctx)
        if ctx.message.startswith("hi"):
            return Answer("Hello from the rules.")
        return Route(self.route)


class MetadataTests(RouteTestCase):
    async def test_examples_are_listed_under_their_agent(self) -> None:
        examples = AgentMetadata(
            display_name="Builder",
            description="Builds apps.",
            capabilities=["apps"],
            usage_guidance="App work.",
            examples=["build me a todo app", "scaffold a workflow"],
        )
        await self._host(RoutingLLMProvider("builder"), builder_metadata=examples)
        await self._route("build it")

        [request] = self.provider.requests
        self.assertIn(
            "- builder | Builder: Builds apps.\n"
            "  Capabilities: apps\n"
            "  Guidance: App work.\n"
            "  Examples:\n"
            "    - build me a todo app\n"
            "    - scaffold a workflow\n",
            request.system,
        )

    async def test_a_hidden_agent_is_not_listed_or_picked_but_can_be_named(self) -> None:
        await self._host(RoutingLLMProvider("builder"), pilot_metadata=_hidden())
        await self._route("build it")

        [request] = self.provider.requests
        self.assertNotIn("- pilot", request.system)
        self.assertEqual(
            request.provider_options["structured_output"]["properties"]["route"]["enum"],
            ["builder", WORKFLOW_MANAGER_AGENT_ID, "companion"],
        )
        _, route, routed = await self._route("fly it", route_to="pilot")
        self.assertEqual((route["agent_id"], route["picked_by"]), ("pilot", "caller"))
        self.assertEqual(routed["response"]["text"], "flew it")

    async def test_the_model_cannot_route_to_a_hidden_agent(self) -> None:
        await self._host(RoutingLLMProvider("pilot"), pilot_metadata=_hidden())
        request_id = await self._submit("fly it")

        async for event in self.host.get_client(COMPANION_AGENT_ID).stream_response(request_id, timeout=15):
            if event.get("event") in {"request.completed", "request.error", "request.cancelled"}:
                self.assertEqual(event["event"], "request.error", event)
                break
        [entry] = await self.memory.read_entries("s-1")
        self.assertEqual(entry["metadata"]["type"], "failed_request")
        self.assertIn("'pilot', which is not a route", entry["metadata"]["error"]["error"])


class CustomCompanionTests(RouteTestCase):
    async def test_custom_instructions_come_before_the_output_paragraph_and_agents(self) -> None:
        class _Voice(CompanionSpec):
            def instructions(self) -> str:
                return "You are the front desk."

        await self._host(RoutingLLMProvider("builder"), companion=_Voice())
        await self._route("build it")

        [request] = self.provider.requests
        self.assertTrue(
            request.system.startswith(
                f"You are the front desk.\n\n{OUTPUT_INSTRUCTIONS.rstrip()}\n\nAGENTS\n"
            )
        )
        self.assertNotIn(INSTRUCTIONS.rstrip(), request.system)

    async def test_a_custom_decide_routes_with_no_model_call(self) -> None:
        companion = _RuleCompanion()
        await self._host(RoutingLLMProvider("pilot"), companion=companion)

        request_id, route, routed = await self._route("build it")

        self.assertEqual(self.provider.requests, [])
        self.assertEqual((route["agent_id"], route["picked_by"]), ("builder", "companion"))
        self.assertEqual(routed["response"]["text"], "built it")
        [ctx] = companion.contexts
        self.assertEqual(ctx.message, "build it")
        self.assertEqual(ctx.routes, ["builder", "pilot", WORKFLOW_MANAGER_AGENT_ID, "companion"])
        self.assertTrue(ctx.system_prompt.startswith("You route for the rule host.\n\n"))
        events = await self.store.list_request_events(request_id)
        end = next(e for e in events if e.dedupe_key == "route.completed")
        self.assertEqual(
            end.payload["output"], {"route": "builder", "task": "", "final": True, "answer": ""}
        )
        self.assertEqual(end.payload["context_tokens"], 0)

    async def test_a_custom_answer_is_the_companions_entry(self) -> None:
        await self._host(RoutingLLMProvider("pilot"), companion=_RuleCompanion())
        request_id = await self._submit("hi there")

        data = await self._end(COMPANION_AGENT_ID, request_id)

        self.assertEqual(data["response"]["text"], "Hello from the rules.")
        [entry] = await self.memory.read_entries("s-1")
        self.assertEqual(
            (entry["agent_id"], entry["agent_response"]), (COMPANION_AGENT_ID, "Hello from the rules.")
        )

    async def test_a_recovered_request_does_not_decide_again(self) -> None:
        companion = _RuleCompanion()
        await self._host(RoutingLLMProvider("pilot"), companion=companion)
        request_id, _, _ = await self._route("build it")

        events = await self.store.list_request_events(request_id)
        start = next(e for e in events if e.event_type == RuntimeEventType.INVOKE_AGENT_START.value)
        await RequestRun(
            self.companion,
            request_id=request_id,
            message="build it",
            session_id="s-1",
            request_metadata=dict(start.payload["request_metadata"]),
        ).run()

        self.assertEqual(len(companion.contexts), 1)

    async def test_a_route_outside_the_routes_fails_the_request(self) -> None:
        await self._host(
            RoutingLLMProvider("pilot"), companion=_RuleCompanion("pilot"), pilot_metadata=_hidden()
        )
        request_id = await self._submit("fly it")

        async for event in self.host.get_client(COMPANION_AGENT_ID).stream_response(request_id, timeout=15):
            if event.get("event") in {"request.completed", "request.error", "request.cancelled"}:
                self.assertEqual(event["event"], "request.error", event)
                break

    async def test_the_board_summary_uses_the_companions_compaction_prompt(self) -> None:
        await self._host(RoutingLLMProvider("pilot"), companion=_RuleCompanion())
        await self._route("build it")

        summary, _ = await self.companion.compact_session("s-1", reason="manual")

        self.assertTrue(summary)
        self.assertEqual(self.provider.requests[-1].system, "Summarize the rule host's board.")


class _OwnModel(CompanionSpec):
    """A companion with its own model and config."""

    def __init__(self, provider: LLMProvider) -> None:
        self.provider = provider

    def build_llm(self) -> LLMProvider:
        return self.provider

    def build_agent_config(self) -> AgentConfig:
        return AgentConfig(
            agent_id=COMPANION_AGENT_ID,
            system_prompt=self.instructions(),
            max_tokens=777,
            compaction_token_threshold=1,
        )


class _SqlFirst(CompanionSpec):
    """Routes "sql:" messages by rule; leaves the rest to the default call."""

    async def decide(self, ctx: DecideContext) -> Route | Answer:
        if ctx.message.startswith("sql:"):
            return Route("builder")
        return await super().decide(ctx)


class _Returns(CompanionSpec):
    def __init__(self, decision: Any) -> None:
        self.decision = decision

    async def decide(self, ctx: DecideContext) -> Any:
        return self.decision


class CompanionOverrideTests(RouteTestCase):
    async def _error(self, request_id: str) -> str:
        """The companion request's error frame, as text."""
        async for event in self.host.get_client(COMPANION_AGENT_ID).stream_response(request_id, timeout=15):
            if event.get("event") in {"request.completed", "request.error", "request.cancelled"}:
                self.assertEqual(event["event"], "request.error", event)
                return json.dumps(event["data"])
        self.fail("no end frame")

    async def test_a_subclass_model_and_config_are_the_ones_used(self) -> None:
        own = RoutingLLMProvider("pilot")
        await self._host(RoutingLLMProvider("builder"), companion=_OwnModel(own))

        _, route, _ = await self._route("fly it")

        self.assertEqual(route["agent_id"], "pilot")
        self.assertEqual(self.provider.requests, [])
        [request] = own.requests
        self.assertEqual(request.max_tokens, 777)
        # The board's threshold is the subclass's: one entry is enough for an
        # automatic summary, which the default 100k would never write.
        summary, _ = await self.companion.compact_session("s-1", reason="auto")
        self.assertTrue(summary)
        self.assertEqual(len(own.requests), 2)

    async def test_super_decide_is_the_default_call(self) -> None:
        await self._host(RoutingLLMProvider("pilot"), companion=_SqlFirst())

        _, by_rule, _ = await self._route("sql: count signups")
        self.assertEqual(self.provider.requests, [])
        _, by_model, _ = await self._route("fly it")

        self.assertEqual((by_rule["agent_id"], by_model["agent_id"]), ("builder", "pilot"))
        [request] = self.provider.requests
        self.assertEqual(
            request.provider_options["structured_output"]["properties"]["route"]["enum"],
            ["builder", "pilot", WORKFLOW_MANAGER_AGENT_ID, "companion"],
        )

    async def test_a_decision_with_no_model_call_records_no_chat(self) -> None:
        await self._host(RoutingLLMProvider("pilot"), companion=_Returns(Route("builder")))

        request_id, _, _ = await self._route("build it")

        events = await self.store.list_request_events(request_id)
        chats = {RuntimeEventType.CHAT_START.value, RuntimeEventType.CHAT_END.value}
        self.assertEqual([e for e in events if e.event_type in chats], [])
        end = next(e for e in events if e.dedupe_key == "route.completed")
        self.assertEqual((end.event_type, end.loop_index), (RuntimeEventType.STEP_END.value, 0))
        self.assertEqual(end.payload["context_tokens"], 0)

    async def test_an_empty_answer_fails_the_request(self) -> None:
        await self._host(RoutingLLMProvider("pilot"), companion=_Returns(Answer("  ")))

        error = await self._error(await self._submit("hello"))

        self.assertIn("chose to answer but wrote no answer", error)

    async def test_a_decision_that_is_not_a_route_or_answer_fails_the_request(self) -> None:
        await self._host(RoutingLLMProvider("pilot"), companion=_Returns({"route": "builder"}))

        error = await self._error(await self._submit("hello"))

        self.assertIn("must return a Route or an Answer", error)


class _CountingUnconfiguredLLM(_UnconfiguredLLM):
    def __init__(self) -> None:
        self.calls = 0

    async def send(self, request):
        self.calls += 1
        return await super().send(request)


class NoModelTests(RouteTestCase):
    async def test_without_a_provider_key_the_request_fails_on_the_first_call(self) -> None:
        provider = _CountingUnconfiguredLLM()
        await self._host(provider)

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


class ExitEventTests(RouteTestCase):
    async def test_a_runs_exit_goes_to_the_workflow_manager_with_no_companion_call(self) -> None:
        def plan(message: str, results: list[str]):
            if message.startswith("Workflow 'import'"):
                return ("text", "It loaded 6 rows.")
            return ("text", "ok")

        manager = ScriptedManagerLLM(plan)
        await self._host(RoutingLLMProvider("builder"), workflows=True, manager=manager)
        started = await self.host.get_workflow_service().start_run(
            "import",
            workflow_input={"csv_path": "/x.csv"},
            origin_session_id="s-1",
            app_id="app-1",
            policy_id="p-1",
        )

        record = await self._closed_event(f"run:{started.run_id}:exit")

        self.assertEqual(record.source, "workflow")
        self.assertEqual(record.response["text"], "It loaded 6 rows.")
        self.assertEqual(self.provider.requests, [])
        [entry] = await self.memory.read_entries("s-1")
        self.assertEqual(entry["agent_id"], WORKFLOW_MANAGER_AGENT_ID)
        self.assertEqual(entry["metadata"]["route"]["picked_by"], "workflow")
        self.assertEqual(entry["metadata"]["source"], "workflow")
        self.assertTrue(entry["user_message"].startswith("Workflow 'import' run"))


class RelayTests(RouteTestCase):
    async def test_only_the_companion_routes_and_only_into_its_own_session(self) -> None:
        await self._host(RoutingLLMProvider("builder"))
        request_id, _, _ = await self._route("build it")
        relay_url = await self.host._agent_provider._ensure_relay()

        async def submit(caller: str, session_id: str, **loop: Any) -> int:
            token = derive_agent_token(DEFAULT_LOCAL_SECRET, caller)
            parent = {
                "kind": "conversation",
                "request_id": request_id,
                "agent_id": caller,
                "session_id": "s-1",
                "started_by": caller,
                "parent_request_id": request_id,
                **loop,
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
        # Nor into another message's loop.
        self.assertEqual(await submit(COMPANION_AGENT_ID, "s-1", step=2), 403)
        self.assertEqual(
            await submit(
                COMPANION_AGENT_ID, "s-1", root_request_id="other", parent_request_id="other"
            ),
            403,
        )

    async def test_no_agent_but_the_workflow_manager_acts_on_workflows(self) -> None:
        await self._host(RoutingLLMProvider("builder"), workflows=True)
        _, route, _ = await self._route("build it")
        relay_url = await self.host._agent_provider._ensure_relay()
        parent = {"parent": {"request_id": route["request_id"]}}
        statuses: list[int] = []
        for caller in ("builder", COMPANION_AGENT_ID):
            token = derive_agent_token(DEFAULT_LOCAL_SECRET, caller)
            headers = {"Authorization": f"Bearer {token}"}
            async with httpx.AsyncClient(base_url=f"{relay_url}/h2a", headers=headers) as http:
                statuses += [
                    (await http.get("/runs", params={"parent_request_id": route["request_id"]})).status_code,
                    (await http.get("/schedules", params={"parent_request_id": route["request_id"]})).status_code,
                    (await http.post("/workflow/import/run", json={**parent, "input": {"csv_path": "/a"}})).status_code,
                    (await http.post("/workflow/digest/schedule", json={**parent, "cron": "0 7 * * *"})).status_code,
                    (await http.post("/workflow-runs", json={**parent, "definition": {}})).status_code,
                ]
        self.assertEqual(set(statuses), {403})

    async def test_app_agents_have_no_workflow_tools(self) -> None:
        await self._host(RoutingLLMProvider("builder"), workflows=True)
        servers = self.host._agent_provider.agent_servers

        def tools(agent_id: str) -> list[str]:
            agent = servers[agent_id].runtime.build_turn_agent(
                session_id="s-1", trace_id="t-1", parent_kind="conversation"
            )
            return agent.tools.list_tools()

        app_tools = tools("builder")
        self.assertNotIn("manage_workflow", app_tools)
        self.assertNotIn("compose_workflow", app_tools)
        self.assertIn("read_board", app_tools)
        self.assertTrue(
            {"manage_workflow", "compose_workflow", "AskUser"} <= set(tools(WORKFLOW_MANAGER_AGENT_ID))
        )


if __name__ == "__main__":
    unittest.main()
