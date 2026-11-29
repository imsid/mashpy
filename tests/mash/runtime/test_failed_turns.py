"""A failed request's user message is saved as a turn and replayed with its error."""

from __future__ import annotations

import os
import tempfile
import unittest
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from mash.core.llm import LLMProvider
from mash.core.llm.types import LLMContentBlock, LLMResponse, LLMTokenUsage
from mash.memory.board import entry_tokens
from mash.memory.failed_turns import failed_turn_metadata, format_failed_request
from mash.runtime import Host, HostBuilder
from mash.runtime.engine import loop as loop_module
from mash.runtime.engine.loop import RequestRun
from mash.testing.runtime_fixtures import (
    DeterministicAgentSpec,
    RoutingLLMProvider,
    metadata,
    patch_companion_llm,
)

_MALFORMED = "Error code: 400 - bad request"


def _text_response(text: str) -> LLMResponse:
    return LLMResponse(
        thought_summary="",
        text=text,
        tool_calls=[],
        content_blocks=[LLMContentBlock.text(text)],
        stop_reason="end_turn",
        usage=LLMTokenUsage(input_tokens=1, output_tokens=1, total_tokens=2),
    )


class _FailsSecondProvider(LLMProvider):
    """Answers the first and third requests; the second one's call fails terminally."""

    def __init__(self) -> None:
        self.calls: list[list[tuple[str, str]]] = []

    @property
    def model(self) -> str:
        return "test-model"

    async def send(self, request):
        self.calls.append(
            [
                (
                    message.role,
                    "".join(
                        str(block.data.get("text", ""))
                        for block in message.content
                        if block.type == "text"
                    ),
                )
                for message in request.messages
            ]
        )
        if len(self.calls) == 2:
            raise RuntimeError(_MALFORMED)
        return _text_response(f"answer {len(self.calls)}")

    def set_event_logger(self, logger, agent_id: str) -> None:
        del logger, agent_id


class FormatFailedRequestTests(unittest.TestCase):
    def test_names_the_error_and_the_message(self) -> None:
        text = format_failed_request(
            "dive into it",
            failed_turn_metadata({"error_code": "invalid_request", "error": "400  bad\nrequest"}),
        )
        self.assertEqual(
            text,
            "<failed_request>\n"
            "This user message got no reply: the request failed, recorded by the system.\n"
            "Error: invalid_request: 400 bad request\n"
            "User message: dive into it\n"
            "</failed_request>",
        )

    def test_clips_a_long_error(self) -> None:
        text = format_failed_request("m", failed_turn_metadata({"error": "x" * 1000}))
        [line] = [line for line in text.splitlines() if line.startswith("Error: ")]
        self.assertEqual(len(line), len("Error: ") + 300)


class _FailingSecondSpec(DeterministicAgentSpec):
    def __init__(self) -> None:
        super().__init__(agent_id="research")
        self.provider = _FailsSecondProvider()


class FailedTurnReplayTests(unittest.IsolatedAsyncioTestCase):
    async def test_try_again_sees_the_failed_message_and_its_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            spec = _FailingSecondSpec()
            provider = spec.provider
            with patch.dict(
                os.environ, {"MASH_DATA_DIR": tmp, "MASH_DATABASE_URL": ""}
            ), patch_companion_llm(RoutingLLMProvider("research")):
                pool = (
                    HostBuilder()
                    .agent(spec, metadata=metadata())
                    .host(Host(host_id="h", agents=("research",)))
                    .build()
                )
                pool.configure_runtime_database_url("postgresql://test/runtime")
                await pool.start()
                try:
                    async def _ask(message: str) -> str:
                        accepted = await pool.submit_host_request(
                            "h", message=message, session_id="s-1", app_id="app-1", policy_id="p-1"
                        )
                        request_id = accepted["request_id"]
                        async for event in pool.get_client("companion").stream_response(
                            request_id, timeout=10
                        ):
                            if event.get("event") == "request.completed":
                                route = event["data"]["response"]["metadata"]["routed"]
                                break
                        async for event in pool.get_client("research").stream_response(
                            route["request_id"], timeout=10
                        ):
                            if event.get("event") in {"request.completed", "request.error"}:
                                return str(event["event"])
                        raise AssertionError("no terminal event")

                    self.assertEqual(await _ask("refresh my follows"), "request.completed")
                    self.assertEqual(await _ask("dive into the Nvidia story"), "request.error")

                    runtime = pool._agent_provider.agent_servers["research"].runtime
                    first, failed = await runtime.store.read_entries("s-1")
                    self.assertEqual(failed["agent_id"], "research")
                    self.assertEqual(failed["user_message"], "dive into the Nvidia story")
                    self.assertEqual(failed["agent_response"], "")
                    self.assertEqual(failed["metadata"]["type"], "failed_request")
                    self.assertEqual(failed["metadata"]["error"]["error_code"], "invalid_request")
                    # A failed entry's label and error are on the board, so they
                    # count toward its size.
                    self.assertEqual(
                        failed["board_tokens"], first["board_tokens"] + failed["tokens"]
                    )
                    self.assertEqual(
                        failed["tokens"],
                        entry_tokens(
                            agent_id="research",
                            user_message="dive into the Nvidia story",
                            agent_response="",
                            metadata=failed["metadata"],
                        ),
                    )

                    self.assertEqual(await _ask("try again"), "request.completed")

                    # The failed request adds no message of its own: the
                    # board reads user / assistant / user, and the failure sits
                    # at the top of the new message.
                    third = provider.calls[2]
                    self.assertEqual(
                        [role for role, _ in third], ["user", "assistant", "user"]
                    )
                    self.assertEqual(third[0][1], "[entry 1 · research]\nrefresh my follows")
                    self.assertEqual(third[1][1], "answer 1")
                    self.assertEqual(
                        third[2][1],
                        "[entry 2 · research · failed]\n\n"
                        "<failed_request>\n"
                        "This user message got no reply: the request failed, "
                        "recorded by the system.\n"
                        f"Error: invalid_request: {_MALFORMED}\n"
                        "User message: dive into the Nvidia story\n"
                        "</failed_request>\n\n"
                        "try again",
                    )

                    # Cortex reads only the turns that got a reply.
                    app_turns = await runtime.store.list_app_turns("app-1")
                    self.assertEqual(
                        [t["user_message"] for t in app_turns],
                        ["refresh my follows", "try again"],
                    )
                    self.assertEqual(await runtime.store.count_app_turns("app-1"), 2)
                finally:
                    await pool.close()


class FailedTurnScopeTests(unittest.IsolatedAsyncioTestCase):
    def _run(self, request_metadata: dict[str, Any]) -> RequestRun:
        run = RequestRun(
            MagicMock(),
            request_id="r1",
            message="hello",
            session_id="s",
            request_metadata=request_metadata,
        )
        run.trace_id = "t1"
        return run

    async def test_a_request_with_a_parent_saves_no_failed_turn(self) -> None:
        for parent in (
            {"kind": "subagent", "request_id": "p"},
            {"kind": "workflow", "workflow_id": "w"},
        ):
            with patch.object(loop_module, "persist_failed_turn", AsyncMock()) as persist:
                await self._run({"parent": parent})._persist_failed_turn({"error": "x"})
            persist.assert_not_awaited()

    async def test_a_failed_save_is_logged_and_does_not_raise(self) -> None:
        with patch.object(
            loop_module, "persist_failed_turn", AsyncMock(side_effect=RuntimeError("db down"))
        ) as persist, self.assertLogs("mash.runtime.engine.loop", level="ERROR"):
            await self._run({})._persist_failed_turn({"error": "x"})
        persist.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
