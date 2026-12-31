"""A cancelled request's user message is saved as a turn, once, before the cancel is announced."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from typing import Any
from unittest.mock import AsyncMock, patch

from mash.core.llm.types import LLMRequest, LLMResponse
from mash.memory.board import board_label, entry_kind, render_board
from mash.memory.failed_turns import cancelled_turn_metadata, format_cancelled_request
from mash.policies import Policy
from mash.runtime import HostBuilder
from mash.runtime.engine import engine as engine_module
from mash.runtime.engine import route as route_module
from mash.runtime.requests import saves_unanswered_turn
from mash.sessions.service import NewEvent
from mash.testing.runtime_fixtures import (
    DeterministicAgentSpec,
    RoutingLLMProvider,
    patch_companion_llm,
)


def _gate(provider: Any) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold ``provider``'s next call: ``(started, release)``. Later calls pass."""
    started, release = asyncio.Event(), asyncio.Event()
    send = provider.send

    async def held(request: LLMRequest) -> LLMResponse:
        provider.send = send
        started.set()
        await release.wait()
        return await send(request)

    provider.send = held
    return started, release


class CancelledTurnTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.router = RoutingLLMProvider(
            lambda message: "companion" if "hello" in message else "research", answer="Hi!"
        )
        for target in (
            patch.dict(os.environ, {"MASH_DATA_DIR": tmp.name, "MASH_DATABASE_URL": ""}),
            patch_companion_llm(self.router),
        ):
            target.start()
            self.addCleanup(target.stop)
        self.spec = DeterministicAgentSpec(agent_id="research")
        self.host = HostBuilder().agent(self.spec).build()
        self.host.configure_runtime_database_url("postgresql://test/runtime")
        await self.host.start()
        self.addAsyncCleanup(self.host.close)
        await self.host.get_policy_store().put("p-1", Policy())
        self.events = self.host.get_event_service()
        self.memory = self.host._agent_provider.agent_servers["research"].runtime.store
        self.requests = self.host.get_runtime_store()

    async def _post(self, event_id: str, message: str) -> None:
        await self.events.post_event(
            "s-1", NewEvent(event_id=event_id, app_id="app-1", policy_id="p-1", message=message)
        )

    async def _closed(self, event_id: str) -> str:
        for _ in range(500):
            record = await self.events.store.get_event("s-1", event_id)
            if record.status in ("completed", "failed", "cancelled"):
                return record.status
            await asyncio.sleep(0.01)
        self.fail(f"event {event_id} never closed")

    async def _wait(self, event: asyncio.Event) -> None:
        await asyncio.wait_for(event.wait(), 5)

    async def _entries(self) -> list[tuple[str, str, str, str]]:
        return [
            (entry_kind(e), e["agent_id"], e["user_message"], e["agent_response"])
            for e in await self.memory.read_entries("s-1")
        ]

    async def test_a_follow_up_sees_the_request_cancelled_while_its_agent_worked(self) -> None:
        started, release = _gate(self.spec.provider)
        await self._post("e-1", "list the agenda")
        await self._wait(started)

        await self.events.cancel("s-1", "e-1")
        self.assertEqual(await self._closed("e-1"), "cancelled")

        # Saved by the time the event closes, while the last step still runs.
        cancelled = ("cancelled", "research", "list the agenda", "")
        self.assertEqual(await self._entries(), [cancelled])
        seen: list[LLMRequest] = []
        send = self.spec.provider.send

        async def recorded(request: LLMRequest) -> LLMResponse:
            seen.append(request)
            return await send(request)

        self.spec.provider.send = recorded
        await self._post("e-2", "map the above request")
        release.set()
        self.assertEqual(await self._closed("e-2"), "completed")

        # The stopped loop's reply never reached the board.
        entries = await self._entries()
        self.assertEqual(entries[0], cancelled)
        self.assertEqual([e[0] for e in entries], ["cancelled", "turn"])
        [message] = seen[-1].messages
        self.assertEqual(
            message.content[0].data["text"],
            "[entry 1 · research · cancelled]\n\n"
            f"{format_cancelled_request('list the agenda')}\n\n"
            "map the above request",
        )
        # The companion read it too; Cortex reads only the turn with a reply.
        routed_with = self.router.requests[-1].messages[-1].content[0].data["text"]
        self.assertIn("<cancelled_request>", routed_with)
        turns = await self.memory.list_app_turns("app-1")
        self.assertEqual([t["user_message"] for t in turns], ["map the above request"])

    async def test_a_cancel_while_the_companion_decides_leaves_its_one_entry(self) -> None:
        for event_id, message in (("e-1", "list the agenda"), ("e-2", "hello")):
            started, release = _gate(self.router)
            await self._post(event_id, message)
            await self._wait(started)
            record = await self.events.cancel("s-1", event_id)
            self.assertEqual(await self._closed(event_id), "cancelled")
            release.set()
            await asyncio.sleep(0.1)
            self.assertEqual(await self.requests.list_child_requests(record.request_id), [])

        self.assertEqual(
            await self._entries(),
            [
                ("cancelled", "companion", "list the agenda", ""),
                ("cancelled", "companion", "hello", ""),
            ],
        )

    async def test_a_cancel_during_the_handoff_stops_the_routed_request(self) -> None:
        started, release = _gate(self.spec.provider)
        posting, let_post = asyncio.Event(), asyncio.Event()
        client_type = type(self.host.get_client("research"))
        post_request = client_type.post_request

        async def slow_post(client: Any, *args: Any, **kwargs: Any) -> Any:
            if kwargs.get("parent"):  # the handoff, not the event's own request
                posting.set()
                await let_post.wait()
            return await post_request(client, *args, **kwargs)

        with patch.object(client_type, "post_request", slow_post):
            await self._post("e-1", "list the agenda")
            await self._wait(posting)
            cancel = asyncio.create_task(self.events.cancel("s-1", "e-1"))
            await asyncio.sleep(0.05)
            self.assertFalse(cancel.done())
            let_post.set()
            record = await cancel
        self.assertEqual(await self._closed("e-1"), "cancelled")
        release.set()

        [child] = await self.requests.list_child_requests(record.request_id)
        self.assertEqual(child["request_id"], route_module.routed_request_id(record.request_id))
        self.assertEqual(child["status"], "cancelled")
        self.assertEqual(
            await self._entries(), [("cancelled", "research", "list the agenda", "")]
        )

    async def test_a_failed_save_still_cancels(self) -> None:
        started, release = _gate(self.spec.provider)
        await self._post("e-1", "list the agenda")
        await self._wait(started)

        with patch.object(
            engine_module, "persist_cancelled_turn", AsyncMock(side_effect=RuntimeError("db down"))
        ), self.assertLogs("mash.runtime.engine.engine", level="ERROR"):
            await self.events.cancel("s-1", "e-1")
        release.set()

        self.assertEqual(await self._closed("e-1"), "cancelled")
        self.assertEqual(await self._entries(), [])


class CancelledTurnFormatTests(unittest.TestCase):
    def test_a_summary_reads_it_as_stopped_by_the_user(self) -> None:
        entry = {
            "seq": 3,
            "agent_id": "research",
            "user_message": "book it",
            "agent_response": "",
            "metadata": cancelled_turn_metadata(),
        }
        self.assertEqual(entry_kind(entry), "cancelled")
        self.assertEqual(board_label(entry), "[entry 3 · research · cancelled]")
        text = render_board([entry])
        self.assertIn("The user stopped this request", text)
        self.assertIn("User message: book it", text)
        self.assertNotIn("failed", text)

    def test_only_a_request_the_user_started_saves_its_message(self) -> None:
        self.assertTrue(saves_unanswered_turn({}))
        self.assertTrue(saves_unanswered_turn({"parent": {"kind": "conversation"}}))
        self.assertFalse(saves_unanswered_turn({"parent": {"kind": "workflow"}}))


if __name__ == "__main__":
    unittest.main()
