"""Decision agents, and the companion with a decider: one decision call per
request, no LLM call, the decision as structured output.

All with scripted models: no real model is called.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from dataclasses import replace
from typing import Any
from unittest.mock import patch

from mash.agents.companion import COMPANION_AGENT_ID, Answer, CompanionSpec, DecideContext, Route
from mash.agents.cortex import CortexReader, CortexSettings, CortexStore
from mash.agents.workflow_manager import WORKFLOW_MANAGER_AGENT_ID
from mash.core.context import Message, MessageRole
from mash.core.llm.decisions import (
    Choice,
    ChoiceAnswer,
    DecisionProvider,
    DecisionRequest,
    YesNo,
    YesNoAnswer,
)
from mash.runtime import AgentMetadata, DecisionAgentSpec, HostBuilder
from mash.otel.projection import project_request
from mash.runtime.engine.loop import RequestRun
from mash.runtime.events.analysis import analyze_projection
from mash.runtime.events import RuntimeEventType
from mash.testing.runtime_fixtures import (
    DEFAULT_POLICY,
    RoutingLLMProvider,
    ScriptedDecisionProvider,
    build_spec,
    patch_companion_llm,
    route_answer,
)
from mash.tools.registry import ToolRegistry

TRIAGE_ANSWERS = {
    "team": ChoiceAnswer("billing", {"billing": 0.92, "technical": 0.05, "other": 0.03}, 0.92),
    "urgent": YesNoAnswer(0.97, 0.97),
}


class TriageAgent(DecisionAgentSpec):
    def __init__(self, decider: DecisionProvider, board_messages: int | None = None) -> None:
        self.decider = decider
        self.board_messages = board_messages

    def get_agent_id(self) -> str:
        return "triage"

    def build_metadata(self) -> AgentMetadata:
        return AgentMetadata(
            display_name="Triage",
            description="Sorts a support ticket by team and urgency.",
            capabilities=["tickets"],
            usage_guidance="Support tickets.",
        )

    def build_decider(self) -> DecisionProvider:
        return self.decider

    def decision_board_messages(self) -> int | None:
        return self.board_messages

    def build_decision_request(self, message: str, board: list[Message]) -> DecisionRequest:
        return DecisionRequest(
            input=[*board, Message(role=MessageRole.USER, content=message)],
            questions={
                "team": Choice(
                    "Which team handles the ticket in the last message?",
                    {"billing": "charges", "technical": "bugs", "other": ""},
                ),
                "urgent": YesNo("Does the customer need help today?"),
            },
        )


class DecisionTestCase(unittest.IsolatedAsyncioTestCase):
    async def _host(
        self,
        llm: Any,
        *,
        triage: DecisionAgentSpec | None = None,
        companion: CompanionSpec | None = None,
    ) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for target in (
            patch.dict(os.environ, {"MASH_DATA_DIR": tmp.name, "MASH_DATABASE_URL": ""}),
            patch_companion_llm(llm),
        ):
            target.start()
            self.addCleanup(target.stop)
        builder = HostBuilder().agent(build_spec(agent_id="builder", response_text="built it"))
        if triage is not None:
            builder = builder.agent(triage)
        if companion is not None:
            builder = builder.companion(companion)
        self.host = builder.build()
        self.host.configure_runtime_database_url("postgresql://test/runtime")
        await self.host.start()
        self.addAsyncCleanup(self.host.close)
        self.llm = llm
        self.store = self.host.get_runtime_store()
        self.memory = self.host._agent_provider.agent_servers[COMPANION_AGENT_ID].runtime.store

    async def _submit(self, message: str, **kw: Any) -> str:
        accepted = await self.host.submit_request(
            message=message, session_id="s-1", app_id="app-1", policy_id="p-1", **kw
        )
        return accepted["request_id"]

    async def _frame(self, agent_id: str, request_id: str) -> dict[str, Any]:
        async for event in self.host.get_client(agent_id).stream_response(request_id, timeout=15):
            if event.get("event") in {"request.completed", "request.error", "request.cancelled"}:
                return event
        self.fail("no end frame")

    async def _end(self, agent_id: str, request_id: str) -> dict[str, Any]:
        event = await self._frame(agent_id, request_id)
        self.assertEqual(event["event"], "request.completed", event)
        return event["data"]

    async def _route(self, message: str, **kw: Any) -> tuple[str, dict[str, Any], dict[str, Any]]:
        request_id = await self._submit(message, **kw)
        data = await self._end(COMPANION_AGENT_ID, request_id)
        route = data["response"]["metadata"]["routed"]
        routed = await self._end(route["agent_id"], route["request_id"])
        return request_id, route, routed


class DecisionAgentTests(DecisionTestCase):
    async def test_a_routed_request_is_one_decision_call_and_its_reply(self) -> None:
        decider = ScriptedDecisionProvider(TRIAGE_ANSWERS)
        await self._host(RoutingLLMProvider("triage"), triage=TriageAgent(decider))

        _, route, routed = await self._route("my card was charged twice")

        self.assertEqual(route["agent_id"], "triage")
        self.assertEqual(routed["response"]["text"], "- team: billing (0.92)\n- urgent: yes (0.97)")
        structured = routed["response"]["structured_output"]
        self.assertEqual(structured["answers"]["team"]["choice"], "billing")
        self.assertEqual(structured["answers"]["urgent"]["probability"], 0.97)
        self.assertEqual(structured["model"], "test-decision-model")
        [request] = decider.requests
        self.assertEqual(
            [(m.role, m.content) for m in request.input],
            [(MessageRole.USER, "my card was charged twice")],
        )
        # Only the companion's routing call went to an LLM.
        self.assertEqual(len(self.llm.requests), 1)
        [entry] = await self.memory.read_entries("s-1")
        self.assertEqual(
            (entry["agent_id"], entry["user_message"], entry["agent_response"]),
            ("triage", "my card was charged twice", "- team: billing (0.92)\n- urgent: yes (0.97)"),
        )
        self.assertEqual(
            entry["metadata"]["route"],
            {"choice": "triage", "picked_by": "companion", "final": True},
        )

        events = await self.store.list_request_events(route["request_id"])
        end = next(e for e in events if e.dedupe_key == "decision.completed")
        self.assertEqual(end.event_type, RuntimeEventType.CHAT_END.value)
        self.assertEqual(end.payload["output"]["response"]["answers"]["team"]["choice"], "billing")
        self.assertEqual(end.payload["attributes"]["gen_ai.request.model"], "test-decision-model")
        self.assertEqual(end.payload["attributes"]["gen_ai.provider.name"], "test")
        loaded = next(e for e in events if e.dedupe_key == "context.loaded")
        self.assertEqual(loaded.payload["board"], {"up_to": 0})

    async def test_a_named_decision_agent_is_reached_directly(self) -> None:
        decider = ScriptedDecisionProvider(TRIAGE_ANSWERS)
        await self._host(RoutingLLMProvider("builder"), triage=TriageAgent(decider))

        _, route, routed = await self._route("refund please", route_to="triage")

        self.assertEqual((route["agent_id"], route["picked_by"]), ("triage", "caller"))
        self.assertEqual(routed["response"]["text"], "- team: billing (0.92)\n- urgent: yes (0.97)")
        self.assertEqual(self.llm.requests, [])

    async def test_it_reads_the_last_n_board_entries(self) -> None:
        decider = ScriptedDecisionProvider(TRIAGE_ANSWERS)
        await self._host(
            RoutingLLMProvider(lambda m: "triage" if m == "and this?" else "builder"),
            triage=TriageAgent(decider, board_messages=1),
        )
        await self._route("one")
        await self._route("two")

        await self._route("and this?")

        [request] = decider.requests
        self.assertEqual(
            [(m.role, m.content) for m in request.input],
            [
                (MessageRole.USER, "[entry 2 · builder]\ntwo"),
                (MessageRole.ASSISTANT, "built it"),
                (MessageRole.USER, "and this?"),
            ],
        )

    async def test_a_recovered_request_does_not_decide_again(self) -> None:
        decider = ScriptedDecisionProvider(TRIAGE_ANSWERS)
        await self._host(RoutingLLMProvider("triage"), triage=TriageAgent(decider))
        _, route, _ = await self._route("my card was charged twice")

        runtime = self.host._agent_provider.agent_servers["triage"].runtime
        events = await self.store.list_request_events(route["request_id"])
        start = next(e for e in events if e.event_type == RuntimeEventType.INVOKE_AGENT_START.value)
        await RequestRun(
            runtime,
            request_id=route["request_id"],
            message="my card was charged twice",
            session_id="s-1",
            request_metadata=dict(start.payload["request_metadata"]),
        ).run()

        self.assertEqual(len(decider.requests), 1)
        self.assertEqual(len(await self.memory.read_entries("s-1")), 1)

    async def test_a_request_for_its_own_structured_output_fails(self) -> None:
        decider = ScriptedDecisionProvider(TRIAGE_ANSWERS)
        await self._host(RoutingLLMProvider("triage"), triage=TriageAgent(decider))
        runtime = self.host._agent_provider.agent_servers["triage"].runtime

        accepted = await runtime.submit_request(
            message="sort this",
            session_id="s-2",
            policy=DEFAULT_POLICY,
            structured_output={"type": "object", "properties": {}, "additionalProperties": False},
            app_id="app-1",
            policy_id="p-1",
        )
        event = await self._frame("triage", accepted["request_id"])

        self.assertEqual(event["event"], "request.error", event)
        self.assertIn("its structured output is its decision", str(event["data"]))
        self.assertEqual(decider.requests, [])

    def test_a_decision_agent_with_tools_is_refused(self) -> None:
        class _WithTools(TriageAgent):
            def enable_runtime_tools(self) -> bool:
                return True

        with self.assertRaisesRegex(ValueError, "decision agent 'triage' has no tools"):
            HostBuilder().agent(_WithTools(ScriptedDecisionProvider({})))


class DecisionUsageTests(DecisionTestCase):
    """Decision model calls are tagged, and their tokens roll up apart."""

    async def test_decision_tokens_roll_up_apart_from_llm_tokens(self) -> None:
        decider = ScriptedDecisionProvider(TRIAGE_ANSWERS)
        await self._host(RoutingLLMProvider("triage"), triage=TriageAgent(decider))
        _, route, _ = await self._route("my card was charged twice")

        events = await self.store.list_request_events(route["request_id"])
        end = next(e for e in events if e.dedupe_key == "decision.completed")
        self.assertEqual(end.payload["attributes"]["mash.model.kind"], "decision")
        analysis = analyze_projection(project_request(events))
        self.assertEqual((analysis.input_tokens, analysis.decision_tokens), (11, 11))

        [trace] = await self.store.list_recent_traces("triage", session_id="s-1")
        self.assertEqual((trace["total_tokens"], trace["decision_tokens"]), (11, 11))
        sessions = await self.store.list_sessions()
        [session] = [s for s in sessions["sessions"] if s["session_id"] == "s-1"]
        # The companion's LLM call (3 in, 1 out) and the decision call (11 in).
        self.assertEqual((session["total_tokens"], session["decision_tokens"]), (15, 11))
        usage = await self.store.session_usage("s-1")
        self.assertEqual(usage["decision_tokens"], 11)
        by_agent = {a["agent_id"]: a["decision_tokens"] for a in usage["agents"]}
        self.assertEqual(by_agent, {COMPANION_AGENT_ID: 0, "triage": 11})

    async def test_agents_are_described_with_their_model_kind(self) -> None:
        companion = _DecidingCompanion(ScriptedDecisionProvider(route_answer("builder")))
        await self._host(
            RoutingLLMProvider("pilot"),
            triage=TriageAgent(ScriptedDecisionProvider(TRIAGE_ANSWERS)),
            companion=companion,
        )

        models = {a["agent_id"]: a["model"] for a in self.host.describe_agents()}

        self.assertEqual(models["triage"], {"kind": "decision", "name": "test-decision-model", "llm": None})
        self.assertEqual(models["builder"], {"kind": "llm", "name": "test-model", "llm": None})
        # The companion routes with its decider; its LLM writes summaries.
        self.assertEqual(
            models[COMPANION_AGENT_ID],
            {"kind": "decision", "name": "test-decision-model", "llm": "test-model"},
        )


class _DecidingCompanion(CompanionSpec):
    def __init__(self, decider: DecisionProvider, board_messages: int | None = None) -> None:
        self.decider = decider
        self.board_messages = board_messages

    def build_decider(self) -> DecisionProvider:
        return self.decider

    def decision_board_messages(self) -> int | None:
        return self.board_messages


class _FallbackCompanion(_DecidingCompanion):
    """Lets the LLM answer when the decision model picks ``companion``."""

    async def decide(self, ctx: DecideContext) -> Route | Answer:
        decision = await super().decide(ctx)
        if isinstance(decision, Answer):
            return await super().decide(replace(ctx, decider=None, route_request=None))
        return decision


class CompanionDeciderTests(DecisionTestCase):
    async def test_the_decision_request_leaves_out_the_apps_profile(self) -> None:
        decider = ScriptedDecisionProvider(route_answer("builder", 0.91))
        await self._host(RoutingLLMProvider("pilot"), companion=_DecidingCompanion(decider))
        store = CortexStore("postgresql://test/runtime")
        store._mem.profiles["app-1"] = "Prefers metric units."
        runtime = self.host._agent_provider.agent_servers[COMPANION_AGENT_ID].runtime
        runtime.enable_cortex(CortexReader(store, CortexSettings()))

        await self._route("build it")

        [request] = decider.requests
        self.assertNotIn("Prefers metric units.", repr(request))

    async def test_the_companion_routes_with_its_decider_and_no_llm_call(self) -> None:
        decider = ScriptedDecisionProvider(route_answer("builder", 0.91))
        await self._host(RoutingLLMProvider("pilot"), companion=_DecidingCompanion(decider))

        request_id, route, routed = await self._route("build it")

        self.assertEqual((route["agent_id"], route["picked_by"]), ("builder", "companion"))
        self.assertEqual(routed["response"]["text"], "built it")
        self.assertEqual(self.llm.requests, [])
        [request] = decider.requests
        question = request.questions["route"]
        self.assertIsInstance(question, Choice)
        self.assertEqual(list(question.options), ["builder", WORKFLOW_MANAGER_AGENT_ID, "companion"])
        self.assertTrue(question.options["builder"].startswith("builder | Research: Research specialist"))
        self.assertIn("Workflows it runs:", question.options[WORKFLOW_MANAGER_AGENT_ID])
        self.assertEqual([(m.role, m.content) for m in request.input], [(MessageRole.USER, "build it")])
        events = await self.store.list_request_events(request_id)
        end = next(e for e in events if e.dedupe_key == "route.completed")
        self.assertEqual(end.event_type, RuntimeEventType.STEP_END.value)
        self.assertEqual(
            end.payload["output"],
            {
                "route": "builder",
                "task": "",
                "final": True,
                "answer": "",
                "probabilities": {"builder": 0.91},
            },
        )
        self.assertEqual(end.payload["context_tokens"], 11)
        [call] = [e for e in events if e.event_type == RuntimeEventType.CHAT_END.value]
        self.assertEqual(call.payload["attributes"]["gen_ai.request.model"], "test-decision-model")
        self.assertEqual(call.payload["attributes"]["mash.model.kind"], "decision")

    async def test_an_llm_call_inside_decide_is_recorded_as_its_own_llm_step(self) -> None:
        decider = ScriptedDecisionProvider(route_answer("companion"))
        llm = RoutingLLMProvider("companion", answer="Hello.")
        await self._host(llm, companion=_FallbackCompanion(decider))

        request_id = await self._submit("hi")
        data = await self._end(COMPANION_AGENT_ID, request_id)

        self.assertEqual(data["response"]["text"], "Hello.")
        events = await self.store.list_request_events(request_id)
        starts = [e for e in events if e.event_type == RuntimeEventType.CHAT_START.value]
        ends = [e for e in events if e.event_type == RuntimeEventType.CHAT_END.value]
        self.assertEqual([e.loop_index for e in starts], [0, 1])
        self.assertEqual([e.loop_index for e in ends], [0, 1])
        decision, answer = (e.payload["attributes"] for e in ends)
        self.assertEqual(
            (decision["mash.model.kind"], decision["gen_ai.request.model"]),
            ("decision", "test-decision-model"),
        )
        self.assertNotIn("mash.model.kind", answer)
        self.assertEqual(answer["gen_ai.request.model"], "test-model")
        self.assertEqual(
            (answer["gen_ai.usage.input_tokens"], answer["gen_ai.usage.output_tokens"]), (3, 1)
        )
        steps = [e for e in events if e.event_type == RuntimeEventType.STEP_END.value]
        self.assertEqual(
            [(e.loop_index, e.dedupe_key) for e in steps],
            [(0, "route.call.0.step"), (1, "route.completed")],
        )
        analysis = analyze_projection(project_request(events))
        self.assertEqual((analysis.input_tokens, analysis.decision_tokens), (14, 11))
        self.assertEqual(analysis.step_count, 2)
        sessions = await self.store.list_sessions()
        [session] = [s for s in sessions["sessions"] if s["session_id"] == "s-1"]
        self.assertEqual((session["total_tokens"], session["decision_tokens"]), (15, 11))

    async def test_when_the_companion_wins_it_replies_with_the_agent_list(self) -> None:
        decider = ScriptedDecisionProvider(route_answer("companion"))
        await self._host(RoutingLLMProvider("pilot"), companion=_DecidingCompanion(decider))

        request_id = await self._submit("hi")
        data = await self._end(COMPANION_AGENT_ID, request_id)

        text = data["response"]["text"]
        self.assertTrue(text.startswith("I'm not sure which agent this is for. You can ask:\n- builder: "))
        self.assertIn(f"- {WORKFLOW_MANAGER_AGENT_ID}: ", text)
        self.assertTrue(text.endswith("Or name one with @, like @builder."))
        self.assertEqual(self.llm.requests, [])
        [entry] = await self.memory.read_entries("s-1")
        self.assertEqual((entry["agent_id"], entry["agent_response"]), (COMPANION_AGENT_ID, text))

    async def test_the_companion_reads_the_last_n_entries(self) -> None:
        decider = ScriptedDecisionProvider(route_answer("builder"))
        await self._host(
            RoutingLLMProvider("pilot"), companion=_DecidingCompanion(decider, board_messages=1)
        )
        await self._route("one")
        await self._route("two")

        await self._route("three")

        self.assertEqual(
            [(m.role, m.content) for m in decider.requests[-1].input],
            [
                (MessageRole.USER, "[entry 2 · builder]\ntwo"),
                (MessageRole.ASSISTANT, "built it"),
                (MessageRole.USER, "three"),
            ],
        )

    async def test_a_route_outside_the_routes_fails(self) -> None:
        decider = ScriptedDecisionProvider(route_answer("nobody"))
        await self._host(RoutingLLMProvider("pilot"), companion=_DecidingCompanion(decider))

        event = await self._frame(COMPANION_AGENT_ID, await self._submit("build it"))

        self.assertEqual(event["event"], "request.error", event)

    async def test_the_decider_closes_with_the_runtime(self) -> None:
        decider = ScriptedDecisionProvider(route_answer("builder"))
        await self._host(RoutingLLMProvider("pilot"), companion=_DecidingCompanion(decider))

        await self.host.close()

        self.assertTrue(decider.closed)


class DecisionAgentSpecTests(unittest.TestCase):
    def test_the_base_class_has_no_tools_llm_or_sandbox(self) -> None:
        spec = TriageAgent(ScriptedDecisionProvider({}))

        self.assertEqual(spec.build_tools().list_tools(), [])
        self.assertEqual(spec.build_skills().list_skills(), [])
        self.assertFalse(spec.enable_runtime_tools())
        self.assertFalse(spec.enable_sandbox())
        self.assertEqual(spec.build_agent_config().agent_id, "triage")
        self.assertIsInstance(spec.build_tools(), ToolRegistry)


if __name__ == "__main__":
    unittest.main()
