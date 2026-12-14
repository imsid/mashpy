"""Worklists in the request loop: the tools and prompt line per request,
references filled in before the step is recorded, and the previews and
approval prompt made from the filled-in calls."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from conftest import build_test_stores
from mash.core.config import AgentConfig
from mash.core.context import ToolCall
from mash.core.llm import LLMProvider
from mash.core.llm.types import LLMContentBlock, LLMRequest, LLMResponse, LLMTokenUsage
from mash.runtime import AgentRuntime, AgentSpec
from mash.runtime.events import RuntimeEventType
from mash.skills.registry import SkillRegistry
from mash.testing.runtime_fixtures import TEST_IDENTITY
from mash.runtime.engine.steps import _with_previews, with_approval
from mash.tools.base import FunctionTool, ToolResult
from mash.tools.registry import ToolRegistry
from mash.tools.refs import RefError
from mash.tools.worklist import WORKLIST_PROMPT, WORKLIST_TOOL_NAMES

REF = {"$worklist": {"name": "nov-review", "prefix": "decision:", "limit": 100}}
VALUES = [{"hash_id": "a", "category": "Shopping"}, {"hash_id": "b", "category": "Home"}]


class _SaveTool:
    name = "save"
    description = "Save decisions."
    requires_approval = False
    parallel_safe = False
    parameters = {"type": "object", "properties": {"decisions": {"type": "array"}}}

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def execute(self, args: dict[str, Any]) -> ToolResult:
        self.calls.append(args)
        return ToolResult.success(f"saved {len(args['decisions'])}")

    def preview(self, args: dict[str, Any]) -> str:
        decisions = args["decisions"]
        return f"{len(decisions)} decisions: " + ", ".join(d["hash_id"] for d in decisions)

    def to_llm_format(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "input_schema": self.parameters}


class _Provider(LLMProvider):
    """Calls save with a reference, then answers; keeps every request."""

    def __init__(self) -> None:
        self.requests: list[LLMRequest] = []

    @property
    def model(self) -> str:
        return "test-model"

    async def send(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        usage = LLMTokenUsage(input_tokens=5, output_tokens=1, total_tokens=6)
        if len(self.requests) == 1:
            arguments = {"decisions": REF}
            return LLMResponse(
                thought_summary="",
                text="",
                tool_calls=[ToolCall(id="call-save", name="save", arguments=arguments)],
                content_blocks=[
                    LLMContentBlock.tool_call(
                        tool_call_id="call-save", name="save", arguments=arguments
                    )
                ],
                stop_reason="tool_call",
                usage=usage,
            )
        return LLMResponse(
            thought_summary="",
            text="done",
            tool_calls=[],
            content_blocks=[LLMContentBlock.text("done")],
            stop_reason="end_turn",
            usage=usage,
        )

    def set_event_logger(self, logger, agent_id: str) -> None:
        del logger, agent_id


class _Spec(AgentSpec):
    def __init__(self) -> None:
        self.provider = _Provider()
        self.save = _SaveTool()

    def get_agent_id(self) -> str:
        return "review"

    def build_tools(self) -> ToolRegistry:
        tools = ToolRegistry()
        tools.register(self.save)
        return tools

    def build_skills(self) -> SkillRegistry:
        return SkillRegistry()

    def build_llm(self) -> LLMProvider:
        return self.provider

    def build_agent_config(self) -> AgentConfig:
        return AgentConfig(agent_id="review", system_prompt="You review transactions.")


class WorklistRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for target in (
            patch.dict(os.environ, {"MASH_DATA_DIR": tmp.name}),
            patch(
                "mash.runtime.service.resolve_database_url",
                return_value="postgresql://test/runtime",
            ),
        ):
            target.start()
            self.addCleanup(target.stop)
        self.runtime_store, self.memory_store = build_test_stores()
        self.fills: list[dict[str, Any]] = []

    def _sandbox(self, sandbox: Any, *, fail: bool = False) -> None:
        async def fill(*, host_api_url: str, token: str, arguments: dict[str, Any]):
            self.fills.append(arguments)
            if fail:
                raise RefError("no worklist named 'nov-review'")
            return {**arguments, "decisions": VALUES}

        for target in (
            patch("mash.runtime.factory.request_sandbox", return_value=sandbox),
            patch("mash.runtime.engine.steps.fill_refs", side_effect=fill),
        ):
            target.start()
            self.addCleanup(target.stop)

    async def _run(self) -> tuple[_Spec, list[Any]]:
        spec = _Spec()
        runtime = AgentRuntime.from_spec(
            spec,
            session_id="s-1",
            runtime_store=self.runtime_store,
            memory_store=self.memory_store,
        )
        await runtime.open()
        self.addAsyncCleanup(runtime.engine.close)
        accepted = await runtime.submit_request(message="go", session_id="s-1", **TEST_IDENTITY)
        for _ in range(500):
            events = await self.runtime_store.list_request_events(accepted["request_id"])
            if any(e.event_type == RuntimeEventType.INVOKE_AGENT_END.value for e in events):
                return spec, events
            await asyncio.sleep(0.01)
        self.fail("the request never ended")

    @staticmethod
    def _events(events: list[Any], event_type: RuntimeEventType) -> list[Any]:
        return [e for e in events if e.event_type == event_type.value]

    async def test_a_request_with_a_sandbox_gets_the_tools_and_the_prompt_line(self) -> None:
        self._sandbox(("http://host", "tok"))

        spec, _ = await self._run()

        first = spec.provider.requests[0]
        self.assertTrue(str(first.system).startswith("You review transactions."))
        self.assertIn(WORKLIST_PROMPT, str(first.system))
        names = {tool.name for tool in first.tools}
        self.assertTrue(set(WORKLIST_TOOL_NAMES) <= names)

    async def test_a_request_without_a_sandbox_gets_neither(self) -> None:
        self._sandbox(None)

        spec, _ = await self._run()

        first = spec.provider.requests[0]
        self.assertNotIn(WORKLIST_PROMPT, str(first.system))
        self.assertFalse(set(WORKLIST_TOOL_NAMES) & {tool.name for tool in first.tools})

    async def test_a_reference_is_filled_in_before_the_step_is_recorded(self) -> None:
        self._sandbox(("http://host", "tok"))

        spec, events = await self._run()

        self.assertEqual(spec.save.calls, [{"decisions": VALUES}])
        self.assertEqual(self.fills, [{"decisions": REF}])
        [chat_end] = [
            e
            for e in self._events(events, RuntimeEventType.CHAT_END)
            if e.payload.get("tool_calls")
        ]
        self.assertEqual(chat_end.payload["tool_calls"][0]["arguments"], {"decisions": VALUES})
        [start] = self._events(events, RuntimeEventType.EXECUTE_TOOL_START)
        self.assertEqual(start.payload["arguments"], {"decisions": VALUES})
        # The preview is the tool's own, from the filled-in values.
        self.assertEqual(chat_end.payload["tool_calls"][0]["preview"], "2 decisions: a, b")
        self.assertEqual(start.payload["preview"], "2 decisions: a, b")
        # The model's own message keeps the reference, not the values.
        [call_block] = [
            block
            for message in spec.provider.requests[1].messages
            for block in message.content
            if block.type == "tool_call"
        ]
        self.assertEqual(call_block.data["arguments"], {"decisions": REF})

    async def test_a_reference_that_cannot_be_filled_is_an_error_for_the_model(self) -> None:
        self._sandbox(("http://host", "tok"), fail=True)

        spec, events = await self._run()

        self.assertEqual(spec.save.calls, [])
        self.assertEqual(len(self.fills), 2)  # before the step is recorded, and when run
        [end] = self._events(events, RuntimeEventType.EXECUTE_TOOL_END)
        self.assertTrue(end.payload["result"]["is_error"])
        self.assertIn("no worklist named 'nov-review'", end.payload["result"]["content"])


class ApprovalPromptTests(unittest.TestCase):
    """The approval names each call it asks about by its preview."""

    def _runtime(self) -> Any:
        tools = ToolRegistry()
        for name, approve in (("deploy", True), ("search", False), ("drop", True)):
            tools.register(
                FunctionTool(
                    name,
                    "d",
                    {"type": "object"},
                    _noop,
                    requires_approval=approve,
                    preview=(lambda args: f"Deploy {args['env']}") if name == "deploy" else None,
                )
            )
        return SimpleNamespace(agent=SimpleNamespace(tools=tools))

    def test_one_call_is_named_in_the_question(self) -> None:
        runtime = self._runtime()
        action = _with_previews(
            runtime,
            {
                "tool_calls": [
                    {"id": "c1", "name": "deploy", "arguments": {"env": "prod"}},
                    {"id": "c2", "name": "search", "arguments": {"q": "x"}},
                ]
            },
        )

        interaction = with_approval(runtime, action)["interaction"]

        self.assertEqual(interaction["prompt"], "Approve Deploy prod?")
        self.assertEqual(
            interaction["tool_calls"], [{"id": "c1", "name": "deploy", "preview": "Deploy prod"}]
        )

    def test_several_calls_are_listed(self) -> None:
        runtime = self._runtime()
        action = _with_previews(
            runtime,
            {
                "tool_calls": [
                    {"id": "c1", "name": "deploy", "arguments": {"env": "prod"}},
                    {"id": "c2", "name": "drop", "arguments": {"rows": [1, 2, 3]}},
                ]
            },
        )

        prompt = with_approval(runtime, action)["interaction"]["prompt"]

        self.assertEqual(prompt, "Approve these calls?\n- Deploy prod\n- drop(rows=[3 items])")

    def test_no_call_needing_approval_asks_nothing(self) -> None:
        runtime = self._runtime()
        action = {"tool_calls": [{"id": "c2", "name": "search", "arguments": {}}]}
        self.assertNotIn("interaction", with_approval(runtime, action))


async def _noop(args: dict[str, Any]) -> ToolResult:
    return ToolResult.success("ok")


if __name__ == "__main__":
    unittest.main()
