"""AgentClient sends H2A 0.4.0 fields and the bearer token."""

from __future__ import annotations

import functools
import unittest
from unittest.mock import patch

import httpx

from mash.runtime.client import AgentClient
from mash.runtime.server import AgentServer

from test_agent_server_submit import _Runtime
from mash.testing.runtime_fixtures import TEST_IDENTITY


class AgentClientSubmitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.runtime = _Runtime()
        transport = httpx.ASGITransport(app=AgentServer(self.runtime, token="tok-1").app)
        client_patch = patch(
            "mash.runtime.client.httpx.AsyncClient",
            functools.partial(httpx.AsyncClient, transport=transport),
        )
        client_patch.start()
        self.addCleanup(client_patch.stop)

    async def test_post_request_sends_new_fields_with_token(self) -> None:
        client = AgentClient("http://agent", "agent-a", token="tok-1")
        parent = {"kind": "workflow", "workflow_id": "changelog", "run_id": "run_9", "task_id": "summarize"}

        request_id = await client.post_request(
            "summarize",
            session_id="s-1",
            request_id="run_9-summarize",
            context="release notes",
            host={"host_id": "assistant", "primary": "agent-a", "subagents": []},
            parent=parent,
            **TEST_IDENTITY,
        )

        self.assertEqual(request_id, "req-1")
        [submission] = self.runtime.submissions
        self.assertEqual(submission["request_id"], "run_9-summarize")
        self.assertEqual(submission["context"], "release notes")
        self.assertEqual(submission["parent"], parent)

    async def test_resubmitting_a_known_request_id_returns_it(self) -> None:
        self.runtime.known["req-a"] = {"request_id": "req-a", "agent_id": "agent-a", "session_id": "s-1", "status": "accepted"}
        client = AgentClient("http://agent", "agent-a", token="tok-1")

        request_id = await client.post_request("again", session_id="s-1", request_id="req-a", **TEST_IDENTITY)

        self.assertEqual(request_id, "req-a")
        self.assertEqual(self.runtime.submissions, [])

    async def test_describe(self) -> None:
        client = AgentClient("http://agent", "agent-a", token="tok-1")

        described = await client.describe()

        self.assertEqual(described["tools"], [{"name": "bash"}])


    async def test_compact_session(self) -> None:
        client = AgentClient("http://agent", "agent-a", token="tok-1")

        result = await client.compact_session("s-1", reason="manual")

        self.assertEqual(result["summary_text"], "summary")
        self.assertEqual(self.runtime.compactions[0]["session_id"], "s-1")


if __name__ == "__main__":
    unittest.main()


class StreamErrorTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_stream_for_an_unknown_request_raises_its_error(self) -> None:
        from mash.runtime.client import AgentClientError

        def handler(request: httpx.Request) -> httpx.Response:
            # A streamed body, as the agent server sends one: unread until read.
            return httpx.Response(
                404,
                headers={"content-type": "application/json"},
                stream=httpx.ByteStream(
                    b'{"error": {"code": "REQUEST_NOT_FOUND", "message": "Request not found"}}'
                ),
            )

        client_patch = patch(
            "mash.runtime.client.httpx.AsyncClient",
            functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handler)),
        )
        client_patch.start()
        self.addCleanup(client_patch.stop)
        client = AgentClient("http://agent", "agent-a", token="tok-1")

        with self.assertRaises(AgentClientError) as raised:
            async for _ in client.stream_response("req-missing"):
                pass
        self.assertIn("status=404", str(raised.exception))
        self.assertIn("Request not found", str(raised.exception))


class InteractionErrorTests(unittest.IsolatedAsyncioTestCase):
    async def _answer(self, status: int, code: str) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, json={"error": {"code": code, "message": code}})

        client_patch = patch(
            "mash.runtime.client.httpx.AsyncClient",
            functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handler)),
        )
        client_patch.start()
        self.addCleanup(client_patch.stop)
        client = AgentClient("http://agent", "agent-a", token="tok-1")
        await client.post_interaction("req-1", interaction_id="itr_1", response="no")

    async def test_each_refusal_raises_its_own_error(self) -> None:
        from mash.runtime.client import InteractionClosedError, InvalidInteractionResponseError

        with self.assertRaises(InvalidInteractionResponseError):
            await self._answer(400, "INVALID_RESPONSE")
        with self.assertRaises(InteractionClosedError):
            await self._answer(409, "INTERACTION_CLOSED")


class CompactRefusedTests(unittest.IsolatedAsyncioTestCase):
    async def test_an_agent_with_no_history_refuses_with_its_reason(self) -> None:
        from mash.runtime.client import AgentRequestRefusedError

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                400,
                json={"error": {"code": "INVALID_REQUEST",
                                "message": "agent 'agent-a' has no history to compact"}},
            )

        client_patch = patch(
            "mash.runtime.client.httpx.AsyncClient",
            functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handler)),
        )
        client_patch.start()
        self.addCleanup(client_patch.stop)
        client = AgentClient("http://agent", "agent-a", token="tok-1")

        with self.assertRaises(AgentRequestRefusedError) as raised:
            await client.compact_session("s-1")
        self.assertIn("no history to compact", str(raised.exception))
