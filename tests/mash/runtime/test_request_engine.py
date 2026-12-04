"""The request engine: crash recovery from the event log, interactions, cancel.

A crash is an engine closed mid-request: its tasks are cancelled and the
request stays ``running``, as when the agent process dies. A second runtime
over the same stores then plays the restarted process.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from typing import Any
from unittest.mock import patch

from conftest import build_test_stores, seed_lifecycle
from mash.runtime import AgentRuntime
from mash.runtime.engine import InteractionClosedError, InvalidInteractionResponseError
from mash.runtime.engine.engine import MAX_RECOVERIES
from mash.runtime.engine.steps import derive_interaction_id, emit_interaction_ack
from mash.runtime.events import RequestStatus, RuntimeEvent, RuntimeEventType
from mash.core.context import ToolCall
from mash.core.llm.types import LLMContentBlock, LLMRequest, LLMResponse, LLMTokenUsage
from mash.testing.runtime_fixtures import (
    TEST_IDENTITY,
    ToolCallingAgentSpec,
    ToolCallingLLMProvider,
)
from mash.tools.ask_user import AskUserTool
from mash.tools.base import ToolResult
from mash.tools.registry import ToolRegistry


class _BlockingTool:
    """Counts its runs; blocks until released."""

    name = "work"
    description = "Do some work."
    requires_approval = False
    parallel_safe = False
    parameters = {"type": "object", "properties": {}}

    def __init__(self) -> None:
        self.runs = 0
        self.release = asyncio.Event()

    async def execute(self, args: dict[str, Any]) -> ToolResult:
        del args
        self.runs += 1
        await self.release.wait()
        return ToolResult.success("worked")

    def to_llm_format(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "input_schema": self.parameters}


class _GatedTool:
    """A tool that needs the user's approval; counts its runs."""

    name = "deploy"
    description = "Deploy."
    requires_approval = True
    parallel_safe = False
    parameters = {"type": "object", "properties": {}}

    def __init__(self) -> None:
        self.runs = 0

    async def execute(self, args: dict[str, Any]) -> ToolResult:
        del args
        self.runs += 1
        return ToolResult.success("deployed")

    def to_llm_format(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "input_schema": self.parameters}


class _Spec(ToolCallingAgentSpec):
    def __init__(self, tool: Any, *, tool_name: str, arguments: dict[str, Any]) -> None:
        super().__init__(agent_id="engine-app", tool_name=tool_name, arguments=arguments)
        self._tool = tool
        self.model_calls = 0
        send = self.provider.send

        async def _counted(request):
            self.model_calls += 1
            return await send(request)

        self.provider.send = _counted  # type: ignore[method-assign]

    def build_tools(self) -> ToolRegistry:
        tools = ToolRegistry()
        tools.register(self._tool)
        return tools


class _TwoStepProvider(ToolCallingLLMProvider):
    """Calls its tool in two separate steps, then answers."""

    async def send(self, request: LLMRequest) -> LLMResponse:
        results = sum(
            1
            for message in request.messages
            for block in message.content
            if block.type == "tool_result"
        )
        if results >= 2:
            return await super().send(request)
        call_id = f"call-{results + 1}"
        return LLMResponse(
            thought_summary="",
            text="",
            tool_calls=[ToolCall(id=call_id, name=self._tool_name, arguments={})],
            content_blocks=[
                LLMContentBlock.tool_call(tool_call_id=call_id, name=self._tool_name, arguments={})
            ],
            stop_reason="tool_call",
            usage=LLMTokenUsage(input_tokens=2, output_tokens=1, total_tokens=3),
        )


class RequestEngineTests(unittest.IsolatedAsyncioTestCase):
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

    async def _runtime(self, spec: Any) -> AgentRuntime:
        runtime = AgentRuntime.from_spec(
            spec,
            session_id="s-1",
            runtime_store=self.runtime_store,
            memory_store=self.memory_store,
        )
        await runtime.open()
        self.addAsyncCleanup(runtime.engine.close)
        return runtime

    async def _events(self, request_id: str, event_type: str) -> list[RuntimeEvent]:
        return [
            e
            for e in await self.runtime_store.list_request_events(request_id)
            if e.event_type == event_type
        ]

    async def _wait_for(self, request_id: str, event_type: str, count: int = 1) -> list[RuntimeEvent]:
        for _ in range(300):
            events = await self._events(request_id, event_type)
            if len(events) >= count:
                return events
            await asyncio.sleep(0.01)
        self.fail(f"{request_id} never reached {count} {event_type}")

    async def _terminal(self, request_id: str) -> RuntimeEvent:
        [end] = await self._wait_for(request_id, RuntimeEventType.INVOKE_AGENT_END.value)
        return end

    def _ask_spec(self) -> _Spec:
        return _Spec(AskUserTool(), tool_name="AskUser", arguments={"question": "Which one?"})

    async def test_a_crashed_request_continues_from_its_events(self) -> None:
        tool = _BlockingTool()
        spec = _Spec(tool, tool_name="work", arguments={})
        first = await self._runtime(spec)
        accepted = await first.submit_request(message="go", session_id="s-1", **TEST_IDENTITY)
        request_id = accepted["request_id"]
        await self._wait_for(request_id, RuntimeEventType.EXECUTE_TOOL_START.value)

        await first.engine.close()  # the process dies mid-tool
        self.assertIs(
            await self.runtime_store.get_request_lifecycle(request_id), RequestStatus.RUNNING
        )

        tool.release.set()
        await self._runtime(spec)  # the restarted process recovers it
        end = await self._terminal(request_id)

        self.assertEqual(end.payload["status"], "ok")
        self.assertEqual(end.payload["response"]["text"], "worked")
        # The tool was mid-call, so it runs again; the model's first turn has
        # its chat.end, so the model is asked only for its final answer.
        self.assertEqual(tool.runs, 2)
        self.assertEqual(spec.model_calls, 2)

    async def test_a_request_starts_after_a_cancelled_run_in_its_session_stops(self) -> None:
        tool = _BlockingTool()
        runtime = await self._runtime(_Spec(tool, tool_name="work", arguments={}))
        first = (await runtime.submit_request(message="go", session_id="s-1", **TEST_IDENTITY))[
            "request_id"
        ]
        await self._wait_for(first, RuntimeEventType.EXECUTE_TOOL_START.value)
        await runtime.cancel_request(first)  # reported cancelled; the tool call goes on

        second = (
            await runtime.submit_request(message="again", session_id="s-1", **TEST_IDENTITY)
        )["request_id"]
        other = (
            await runtime.submit_request(message="elsewhere", session_id="s-2", **TEST_IDENTITY)
        )["request_id"]
        # Another session does not wait.
        await self._wait_for(other, RuntimeEventType.CHAT_START.value)
        await asyncio.sleep(0.1)
        self.assertEqual(await self._events(second, RuntimeEventType.CHAT_START.value), [])

        tool.release.set()
        end = await self._terminal(second)
        self.assertEqual(end.payload["status"], "ok")

    async def test_an_answer_wakes_the_request(self) -> None:
        runtime = await self._runtime(self._ask_spec())
        accepted = await runtime.submit_request(message="ask", session_id="s-1", **TEST_IDENTITY)
        request_id = accepted["request_id"]
        [opened] = await self._wait_for(request_id, RuntimeEventType.INTERACTION_START.value)
        interaction_id = opened.payload["interaction_id"]

        await runtime.answer_interaction(request_id, interaction_id, "the blue one")
        end = await self._terminal(request_id)

        self.assertEqual(end.payload["response"]["text"], "the blue one")
        with self.assertRaises(InteractionClosedError):
            await runtime.answer_interaction(request_id, interaction_id, "another")
        with self.assertRaises(KeyError):
            await runtime.answer_interaction(request_id, "itr_unknown", "x")

    async def test_the_policy_caps_an_interactions_deadline(self) -> None:
        from mash.runtime.engine.loop import RequestRun

        deadlines: dict[str, float] = {}
        await_answer = RequestRun._await_answer

        async def _recorded(run, interaction_id, *, deadline, interaction_type):
            deadlines[run.request_id] = deadline
            return await await_answer(
                run, interaction_id, deadline=deadline, interaction_type=interaction_type
            )

        patcher = patch.object(RequestRun, "_await_answer", _recorded)
        patcher.start()
        self.addCleanup(patcher.stop)
        runtime = await self._runtime(self._ask_spec())
        for wait_max, expected in ((60, 60), (86400, 3600), (None, 3600)):
            with self.subTest(wait_max=wait_max):
                identity = {
                    **TEST_IDENTITY,
                    "policy": {**TEST_IDENTITY["policy"], "wait_max_seconds": wait_max},
                }
                accepted = await runtime.submit_request(
                    message="ask", session_id=f"s-cap-{wait_max}", **identity
                )
                request_id = accepted["request_id"]
                [opened] = await self._wait_for(
                    request_id, RuntimeEventType.INTERACTION_START.value
                )
                self.assertEqual(opened.payload["timeout_seconds"], expected)
                # The deadline the loop waits on: the stored open time plus the
                # stored timeout.
                for _ in range(300):
                    if request_id in deadlines:
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(deadlines[request_id], opened.created_at + expected)
                await runtime.cancel_request(request_id)

    async def test_a_routed_request_asks_the_user_under_a_derived_id(self) -> None:
        runtime = await self._runtime(self._ask_spec())
        accepted = await runtime.submit_request(
            message="ask",
            session_id="s-1",
            **TEST_IDENTITY,
            parent={
                "kind": "conversation",
                "request_id": "parent-1",
                "agent_id": "companion",
                "session_id": "s-1",
                "started_by": "companion",
                "parent_request_id": "parent-1",
            },
        )
        request_id = accepted["request_id"]
        [opened] = await self._wait_for(request_id, RuntimeEventType.INTERACTION_START.value)

        # The first loop's first call, first attempt: the id names that place.
        self.assertEqual(
            opened.payload["interaction_id"],
            derive_interaction_id(f"{request_id}:ask_user.0.open.0.0"),
        )
        await runtime.answer_interaction(request_id, opened.payload["interaction_id"], "red")
        end = await self._terminal(request_id)
        self.assertEqual(end.payload["response"]["text"], "red")

    async def _approval(
        self, session_id: str = "s-1"
    ) -> tuple[_GatedTool, AgentRuntime, str, str]:
        tool = _GatedTool()
        runtime = await self._runtime(_Spec(tool, tool_name="deploy", arguments={}))
        accepted = await runtime.submit_request(
            message="ship", session_id=session_id, **TEST_IDENTITY
        )
        request_id = accepted["request_id"]
        [opened] = await self._wait_for(request_id, RuntimeEventType.INTERACTION_START.value)
        self.assertEqual(opened.payload["type"], "approval")
        return tool, runtime, request_id, opened.payload["interaction_id"]

    async def test_an_approve_runs_an_approval_gated_tool(self) -> None:
        tool, runtime, request_id, interaction_id = await self._approval()

        await runtime.answer_interaction(request_id, interaction_id, "approve")
        end = await self._terminal(request_id)

        self.assertEqual(tool.runs, 1)
        self.assertEqual(end.payload["response"]["text"], "deployed")

    async def test_a_deny_or_skip_does_not_run_the_tool(self) -> None:
        for answer in ("deny", "skip"):
            with self.subTest(answer=answer):
                # A session each: the history of a session holds its earlier
                # tool results, and this model answers once it sees one.
                tool, runtime, request_id, interaction_id = await self._approval(
                    f"s-{answer}"
                )

                await runtime.answer_interaction(request_id, interaction_id, answer)
                await self._terminal(request_id)

                self.assertEqual(tool.runs, 0)
                await runtime.engine.close()

    async def test_each_step_asks_its_own_approval(self) -> None:
        for first, runs in (("approve", 2), ("deny", 1)):
            with self.subTest(first=first):
                tool = _GatedTool()
                spec = _Spec(tool, tool_name="deploy", arguments={})
                spec.provider = _TwoStepProvider(tool_name="deploy", arguments={})
                runtime = await self._runtime(spec)
                accepted = await runtime.submit_request(
                    message="ship twice", session_id=f"s-two-{first}", **TEST_IDENTITY
                )
                request_id = accepted["request_id"]
                [opened] = await self._wait_for(
                    request_id, RuntimeEventType.INTERACTION_START.value
                )
                await runtime.answer_interaction(
                    request_id, opened.payload["interaction_id"], first
                )

                # The second step's call is a new question, whatever the first answer was.
                _, second = await self._wait_for(
                    request_id, RuntimeEventType.INTERACTION_START.value, count=2
                )
                self.assertNotEqual(
                    second.payload["interaction_id"], opened.payload["interaction_id"]
                )
                await runtime.answer_interaction(
                    request_id, second.payload["interaction_id"], "approve"
                )
                await self._terminal(request_id)

                self.assertEqual(tool.runs, runs)
                await runtime.engine.close()

    async def test_an_answer_outside_the_schema_is_refused_and_runs_nothing(self) -> None:
        tool, runtime, request_id, interaction_id = await self._approval()

        for answer in ("no", "Deny", "", None, ["approve"], {"choice": "approve"}):
            with self.subTest(answer=answer):
                with self.assertRaises(InvalidInteractionResponseError):
                    await runtime.answer_interaction(request_id, interaction_id, answer)
        self.assertEqual(await self._events(request_id, RuntimeEventType.INTERACTION_END.value), [])

        await runtime.answer_interaction(request_id, interaction_id, "deny")
        await self._terminal(request_id)
        self.assertEqual(tool.runs, 0)

    async def test_an_answer_stored_before_a_crash_is_used_on_recovery(self) -> None:
        spec = self._ask_spec()
        first = await self._runtime(spec)
        accepted = await first.submit_request(message="ask", session_id="s-1", **TEST_IDENTITY)
        request_id = accepted["request_id"]
        [opened] = await self._wait_for(request_id, RuntimeEventType.INTERACTION_START.value)
        await first.engine.close()
        await emit_interaction_ack(
            first,
            request_id,
            "s-1",
            opened.trace_id,
            interaction_id=opened.payload["interaction_id"],
            response="answered while down",
        )

        await self._runtime(spec)
        end = await self._terminal(request_id)

        self.assertEqual(end.payload["response"]["text"], "answered while down")
        self.assertEqual(
            len(await self._events(request_id, RuntimeEventType.INTERACTION_START.value)), 1
        )

    async def test_an_unanswered_interaction_times_out_with_the_default(self) -> None:
        with patch("mash.tools.ask_user.ASK_USER_DEFAULT_TIMEOUT_SECONDS", 0):
            runtime = await self._runtime(self._ask_spec())
            accepted = await runtime.submit_request(message="ask", session_id="s-1", **TEST_IDENTITY)
            request_id = accepted["request_id"]
            end = await self._terminal(request_id)

        [ack] = await self._events(request_id, RuntimeEventType.INTERACTION_END.value)
        self.assertIs(ack.payload["timed_out"], True)
        self.assertEqual(end.payload["status"], "ok")

    async def test_a_request_past_the_recovery_limit_fails(self) -> None:
        await self.runtime_store.append_event(
            RuntimeEvent(
                request_id="req-loop",
                agent_id="engine-app",
                session_id="s-1",
                trace_id="trace-loop",
                event_type=RuntimeEventType.INVOKE_AGENT_START.value,
                lifecycle=seed_lifecycle(RuntimeEventType.INVOKE_AGENT_START.value),
                dedupe_key="request.accepted",
                payload={"message": "go", "initial_session_id": "s-1"},
            )
        )
        for _ in range(MAX_RECOVERIES):
            await self.runtime_store.count_recovery("req-loop")

        await self._runtime(_Spec(_BlockingTool(), tool_name="work", arguments={}))
        end = await self._terminal("req-loop")

        self.assertEqual(end.payload["status"], "error")
        self.assertEqual(end.payload["error_type"], "recovery_limit")


if __name__ == "__main__":
    unittest.main()
