"""A final step with no answer is retried once, then fails the request."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from typing import Any
from unittest.mock import patch

from conftest import build_test_stores
from mash.core.config import AgentConfig
from mash.core.llm import LLMProvider
from mash.core.llm.types import LLMContentBlock, LLMRequest, LLMResponse, LLMTokenUsage
from mash.runtime import AgentRuntime, AgentSpec
from mash.runtime.events import RuntimeEventType
from mash.skills.registry import SkillRegistry
from mash.testing.runtime_fixtures import TEST_IDENTITY
from mash.tools.registry import ToolRegistry

USAGE = LLMTokenUsage(input_tokens=5, output_tokens=1, total_tokens=6)


def _reply(text: str, *, stop_reason: str = "end_turn", finish_status: str = "completed"):
    return LLMResponse(
        thought_summary="",
        text=text,
        tool_calls=[],
        content_blocks=[LLMContentBlock.text(text)] if text else [],
        stop_reason=stop_reason,
        usage=USAGE,
        provider_metadata={"finish_status": finish_status},
    )


class _Provider(LLMProvider):
    """Answers each call with the next scripted reply; keeps what each call saw."""

    def __init__(self, replies: list[LLMResponse]) -> None:
        self.replies = list(replies)
        self.requests: list[LLMRequest] = []

    @property
    def model(self) -> str:
        return "test-model"

    async def send(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        return self.replies.pop(0)

    def set_event_logger(self, logger, agent_id: str) -> None:
        del logger, agent_id


class _Spec(AgentSpec):
    def __init__(self, replies: list[LLMResponse]) -> None:
        self.provider = _Provider(replies)

    def get_agent_id(self) -> str:
        return "empty-app"

    def build_tools(self) -> ToolRegistry:
        return ToolRegistry()

    def build_skills(self) -> SkillRegistry:
        return SkillRegistry()

    def build_llm(self) -> LLMProvider:
        return self.provider

    def build_agent_config(self) -> AgentConfig:
        return AgentConfig(agent_id="empty-app", system_prompt="You answer.")


class EmptyFinalReplyTests(unittest.IsolatedAsyncioTestCase):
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

    async def _run(self, replies: list[LLMResponse]) -> tuple[_Spec, list[Any], Any]:
        spec = _Spec(replies)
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
            ends = [e for e in events if e.event_type == RuntimeEventType.INVOKE_AGENT_END.value]
            if ends:
                return spec, events, ends[0]
            await asyncio.sleep(0.01)
        self.fail("the request never ended")

    @staticmethod
    def _chat_ends(events: list[Any]) -> list[Any]:
        return [e for e in events if e.event_type == RuntimeEventType.CHAT_END.value]

    async def test_one_empty_reply_is_retried_and_the_answer_kept(self) -> None:
        spec, events, end = await self._run([_reply(""), _reply("the answer")])

        self.assertEqual(end.payload["status"], "ok")
        self.assertEqual(end.payload["response"]["text"], "the answer")
        self.assertEqual(len(spec.provider.requests), 2)
        # The retry reads the step's own context, without the empty attempt in it.
        self.assertEqual(spec.provider.requests[1].messages, spec.provider.requests[0].messages)
        [chat_end] = self._chat_ends(events)
        self.assertEqual(chat_end.payload["assistant_text"], "the answer")
        self.assertEqual(chat_end.payload["finish_status"], "completed")

    async def test_two_empty_replies_fail_the_request(self) -> None:
        spec, events, end = await self._run([_reply(""), _reply("   ")])

        self.assertEqual(end.payload["status"], "error")
        self.assertEqual(end.payload["error_code"], "empty_response")
        self.assertIn("stop_reason=end_turn, finish_status=completed", end.payload["error"])
        self.assertEqual(len(spec.provider.requests), 2)
        self.assertEqual(self._chat_ends(events), [])

    async def test_a_token_limit_stop_with_no_text_is_empty_too(self) -> None:
        cut = _reply("", stop_reason="max_tokens", finish_status="incomplete")

        _, _, end = await self._run([cut, cut])

        self.assertEqual(end.payload["error_code"], "empty_response")
        self.assertIn("stop_reason=max_tokens, finish_status=incomplete", end.payload["error"])

    async def test_a_token_limit_stop_with_text_still_finishes_truncated(self) -> None:
        cut = _reply("half an answ", stop_reason="max_tokens", finish_status="incomplete")

        spec, _, end = await self._run([cut])

        self.assertEqual(end.payload["status"], "ok")
        self.assertEqual(end.payload["response"]["text"], "half an answ")
        self.assertEqual(len(spec.provider.requests), 1)


if __name__ == "__main__":
    unittest.main()
