"""Agent processes: ``build_agent_server`` and the host's H2A relay.

The end-to-end test runs the host app and two agent servers as ASGI apps on
one in-memory "network": the host reaches each agent through its
``AgentClient``, and a primary in its own process calls its subagent through
the host relay, which forwards to the subagent's server. Each hop is a real
H2A HTTP call with the agent's token.
"""

from __future__ import annotations

import functools
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from starlette.testclient import TestClient

from conftest import build_test_stores
from mash.api import create_app
from mash.api.config import MashHostConfig
from mash.api.routes.h2a import build_h2a_router
from mash.agents.companion import COMPANION_AGENT_ID
from mash.runtime import Host, HostBuilder
from mash.runtime.agent_process import HostRelay, build_agent_server
from mash.runtime.events import RequestStatus, RuntimeEvent, RuntimeEventType
from mash.runtime.host.processes import AgentEndpoint
from mash.runtime.host.tokens import agent_for_token, derive_agent_token
from mash.runtime.factory import build_turn_agent
from mash.tools.sandbox import RunCodeTool, SandboxGetTool, SandboxPutTool
from mash.testing.runtime_fixtures import (
    DEFAULT_POLICY,
    RoutingLLMProvider,
    build_spec,
    metadata,
    patch_companion_llm,
)

SECRET = "host-secret"
HOST_SNAPSHOT = {"host_id": "assistant", "agents": ["research"], "workflows": []}


def _build_pool():
    return (
        HostBuilder()
        .agent(build_spec(agent_id="research", response_text="research-ok"), metadata=metadata())
        .host(Host(host_id="assistant", agents=("research",)))
        .build()
    )


class _Network(httpx.AsyncBaseTransport):
    """Routes each request to the ASGI app named by its URL host."""

    def __init__(self, apps: dict[str, Any]) -> None:
        self._transports = {name: httpx.ASGITransport(app=app) for name, app in apps.items()}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self._transports[request.url.host].handle_async_request(request)


class _FixedAgents:
    """Agent servers already running, each addressed by its agent id as host name."""

    async def ensure(self, agent_id: str) -> AgentEndpoint:
        return AgentEndpoint(
            agent_id=agent_id,
            base_url=f"http://{agent_id}",
            token=derive_agent_token(SECRET, agent_id),
        )

    async def stop(self, agent_id: str) -> None:
        del agent_id

    def status(self, agent_id: str) -> str | None:
        del agent_id
        return "running"

    async def close(self) -> None:
        return None


class TokenTests(unittest.TestCase):
    def test_tokens_are_per_agent_and_resolve_back(self) -> None:
        primary = derive_agent_token(SECRET, "primary-app")

        self.assertNotEqual(primary, derive_agent_token(SECRET, "research"))
        self.assertNotEqual(primary, derive_agent_token("other-secret", "primary-app"))
        self.assertEqual(agent_for_token(SECRET, primary, ["research", "primary-app"]), "primary-app")
        self.assertIsNone(agent_for_token(SECRET, "forged", ["research", "primary-app"]))
        self.assertIsNone(agent_for_token(SECRET, "", ["primary-app"]))


class BuildAgentServerTests(unittest.TestCase):
    def test_serves_the_named_agent(self) -> None:
        server = build_agent_server(
            _build_pool(), "research", token="tok", host_api_url="http://host"
        )

        self.assertEqual(server.agent_id, "research")

    def test_host_agents_resolve_to_the_host_relay(self) -> None:
        server = build_agent_server(
            _build_pool(), "companion", token="tok", host_api_url="http://host/"
        )

        relay = server.runtime.get_host_access()
        self.assertIsInstance(relay, HostRelay)
        client = relay.get_client("research")
        self.assertEqual(client.base_url, "http://host/h2a")
        self.assertEqual(client._headers["Authorization"], "Bearer tok")
        self.assertIsNotNone(relay.get_agent_metadata("research"))

    def test_agent_gets_sandbox_tools_when_the_host_has_sandboxes(self) -> None:
        server = build_agent_server(
            _build_pool(), "research", token="tok", host_api_url="http://host", sandbox_tools=True
        )

        self.assertIsInstance(server.runtime.tools.get("run_code"), RunCodeTool)
        turn_agent = build_turn_agent(server.runtime, session_id="s-1")
        run_code = turn_agent.tools.get("run_code")
        self.assertIsInstance(run_code, RunCodeTool)
        self.assertEqual(run_code._relay.base_url, "http://host/sandbox")
        self.assertIn("/home/agent/workspaces/research", run_code.description)
        # No file roots declared, so no tools that read or write the agent's machine.
        self.assertNotIn("sandbox_put", turn_agent.tools)
        self.assertNotIn("sandbox_get", turn_agent.tools)
        self.assertNotIn("bash", turn_agent.tools)

    def test_agent_with_file_roots_gets_the_file_tools(self) -> None:
        spec = build_spec(agent_id="research", response_text="ok")
        spec.sandbox_file_roots = lambda: [Path("/srv/exports")]
        pool = HostBuilder().agent(spec, metadata=metadata()).build()
        server = build_agent_server(
            pool, "research", token="tok", host_api_url="http://host", sandbox_tools=True
        )

        turn_agent = build_turn_agent(server.runtime, session_id="s-1")
        put = turn_agent.tools.get("sandbox_put")
        self.assertIsInstance(put, SandboxPutTool)
        self.assertIsInstance(turn_agent.tools.get("sandbox_get"), SandboxGetTool)
        self.assertIn("/srv/exports", put.description)

    def test_agent_gets_no_sandbox_tools_without_sandboxes(self) -> None:
        server = build_agent_server(
            _build_pool(), "research", token="tok", host_api_url="http://host"
        )

        for name in ("run_code", "sandbox_put", "sandbox_get"):
            self.assertNotIn(name, server.runtime.tools)

    def test_agent_that_does_not_use_the_sandbox_gets_no_sandbox_tools(self) -> None:
        spec = build_spec(agent_id="research", response_text="ok")
        spec.enable_sandbox = lambda: False
        pool = HostBuilder().agent(spec, metadata=metadata()).build()
        server = build_agent_server(
            pool, "research", token="tok", host_api_url="http://host", sandbox_tools=True
        )

        turn_agent = build_turn_agent(server.runtime, session_id="s-1")
        for name in ("run_code", "sandbox_put", "sandbox_get"):
            self.assertNotIn(name, server.runtime.tools)
            self.assertNotIn(name, turn_agent.tools)

    def test_spec_run_code_conflicts_with_sandbox_tools(self) -> None:
        spec = build_spec(agent_id="research", response_text="ok")
        build_tools = spec.build_tools

        def tools_with_run_code():
            tools = build_tools()
            tools.register(
                RunCodeTool(host_api_url="http://elsewhere", token="t", agent_id="research")
            )
            return tools

        spec.build_tools = tools_with_run_code
        pool = HostBuilder().agent(spec, metadata=metadata()).build()
        with self.assertRaisesRegex(ValueError, "registers its own 'run_code' tool"):
            build_agent_server(
                pool, "research", token="tok", host_api_url="http://host", sandbox_tools=True
            )

    def test_unknown_agent_raises(self) -> None:
        with self.assertRaises(ValueError):
            build_agent_server(_build_pool(), "missing", token="tok", host_api_url="http://host")


def _parent(request_id: str, agent_id: str = COMPANION_AGENT_ID) -> dict:
    return {
        "kind": "conversation",
        "request_id": request_id,
        "agent_id": agent_id,
        "session_id": "s-1",
        "started_by": agent_id,
        "parent_request_id": request_id,
    }


class _RecordingClient:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def post_request(self, message: str, **kwargs: Any) -> str:
        self.calls.append({"message": message, **kwargs})
        return "req-routed"

class H2ARelayAuthTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client_for_research = _RecordingClient()
        self.store, self.memory = build_test_stores()
        pool = SimpleNamespace(
            list_agents=lambda: [COMPANION_AGENT_ID, "research", "other"],
            get_client=lambda agent_id: self.client_for_research,
            get_runtime_store=lambda: self.store,
            get_memory_store=lambda agent_id: self.memory,
        )
        app = FastAPI()
        app.include_router(build_h2a_router())
        app.state.runtime_state = SimpleNamespace(pool=pool, host_secret=SECRET)
        self.app = app
        self.http = TestClient(app)
        self._accept("req-1", agent_id=COMPANION_AGENT_ID, app_id="app-1", host=HOST_SNAPSHOT)

    def _accept(
        self,
        request_id: str,
        *,
        agent_id: str,
        app_id: str | None = None,
        parent: dict | None = None,
        host: dict | None = None,
        session_id: str = "s-1",
        event_session_id: str | None = None,
    ) -> None:
        import asyncio

        request_metadata = (
            {"app_id": app_id, "policy_id": "p-1", "policy": DEFAULT_POLICY} if app_id else {}
        )
        if parent is not None:
            request_metadata["parent"] = parent
        if host is not None:
            request_metadata["host"] = host
        if event_session_id is not None:
            request_metadata["event_session_id"] = event_session_id
        asyncio.run(
            self.store.append_event(
                RuntimeEvent(
                    request_id=request_id,
                    agent_id=agent_id,
                    session_id=session_id,
                    event_type=RuntimeEventType.INVOKE_AGENT_START.value,
                    dedupe_key="request.accepted",
                    lifecycle=RequestStatus.RUNNING,
                    payload={"request_metadata": request_metadata},
                )
            )
        )

    def _submit(
        self, *, caller: str = COMPANION_AGENT_ID, target: str = "research", **overrides: Any
    ):
        body = {
            "message": "analyze",
            # A routed request runs in the companion's session.
            "session_id": "s-1",
            "request_id": "req-1-route",
            "host": HOST_SNAPSHOT,
            "parent": _parent("req-1"),
        }
        body.update(overrides)
        return self.http.post(
            f"/h2a/agent/{target}/request",
            json=body,
            headers={"Authorization": f"Bearer {derive_agent_token(SECRET, caller)}"},
        )

    def test_forwards_a_routed_request(self) -> None:
        resp = self._submit()

        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.json()["request_id"], "req-routed")
        [call] = self.client_for_research.calls
        self.assertEqual(call["request_id"], "req-1-route")
        self.assertEqual(call["session_id"], "s-1")
        self.assertEqual(call["host"], HOST_SNAPSHOT)
        self.assertEqual(call["parent"]["agent_id"], COMPANION_AGENT_ID)
        self.assertEqual(
            (call["app_id"], call["policy_id"], call["policy"]), ("app-1", "p-1", DEFAULT_POLICY)
        )

    def test_the_parents_stored_event_session_replaces_the_callers(self) -> None:
        self._accept(
            "req-ev", agent_id=COMPANION_AGENT_ID, app_id="app-1", host=HOST_SNAPSHOT,
            event_session_id="s-user",
        )

        resp = self._submit(parent={**_parent("req-ev"), "event_session_id": "s-forged"})

        self.assertEqual(resp.status_code, 202, resp.text)
        self.assertEqual(self.client_for_research.calls[0]["parent"]["event_session_id"], "s-user")

    def test_a_parent_without_an_event_session_forwards_none(self) -> None:
        resp = self._submit(parent={**_parent("req-1"), "event_session_id": "s-forged"})

        self.assertEqual(resp.status_code, 202, resp.text)
        self.assertNotIn("event_session_id", self.client_for_research.calls[0]["parent"])

    def test_a_matching_app_and_policy_are_forwarded(self) -> None:
        resp = self._submit(app_id="app-1", policy_id="p-1", policy=DEFAULT_POLICY)

        self.assertEqual(resp.status_code, 202)
        self.assertEqual(self.client_for_research.calls[0]["app_id"], "app-1")

    def test_another_app_policy_or_snapshot_is_403(self) -> None:
        for override in (
            {"app_id": "app-2"},
            {"policy_id": "p-2"},
            {"policy": {**DEFAULT_POLICY, "sandbox": False}},
        ):
            with self.subTest(override=override):
                resp = self._submit(**override)
                self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.client_for_research.calls, [])

    def test_a_parent_without_an_app_or_policy_is_400(self) -> None:
        self._accept("req-anon", agent_id=COMPANION_AGENT_ID, host=HOST_SNAPSHOT)

        resp = self._submit(parent=_parent("req-anon"))

        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["error"]["code"], "INVALID_PARENT")
        self.assertEqual(self.client_for_research.calls, [])

    def test_unknown_parent_request_is_400(self) -> None:
        resp = self._submit(parent=_parent("req-missing"))

        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["error"]["code"], "INVALID_PARENT")

    def test_parent_request_of_another_agent_is_403(self) -> None:
        self._accept("req-other", agent_id="other", app_id="app-9")

        resp = self._submit(parent=_parent("req-other"))

        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.client_for_research.calls, [])

    def test_invalid_token_is_401(self) -> None:
        resp = self.http.post(
            "/h2a/agent/research/request",
            json={"message": "analyze"},
            headers={"Authorization": "Bearer forged"},
        )

        self.assertEqual(resp.status_code, 401)

    def test_only_the_companion_routes(self) -> None:
        self._accept("req-o", agent_id="other", app_id="app-1", host=HOST_SNAPSHOT)

        resp = self._submit(caller="other", parent=_parent("req-o", agent_id="other"))

        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.client_for_research.calls, [])

    def test_a_routed_request_runs_in_the_companions_session(self) -> None:
        resp = self._submit(session_id="s-elsewhere")

        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.client_for_research.calls, [])

    def test_the_target_must_be_in_the_parents_stored_host(self) -> None:
        self._accept("req-w", agent_id=COMPANION_AGENT_ID, app_id="app-1",
                     host={**HOST_SNAPSHOT, "agents": ["writer"]})

        resp = self._submit(parent=_parent("req-w"))

        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.client_for_research.calls, [])

    def test_a_host_in_the_body_cannot_widen_the_parents_host(self) -> None:
        # The caller writes the body; only the parent's stored snapshot counts.
        resp = self._submit(target="other", host={**HOST_SNAPSHOT, "agents": ["research", "other"]})

        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.client_for_research.calls, [])

    def test_the_parents_stored_host_is_forwarded(self) -> None:
        resp = self._submit(host={**HOST_SNAPSHOT, "agents": ["research", "other"]})

        self.assertEqual(resp.status_code, 202, resp.text)
        self.assertEqual(self.client_for_research.calls[0]["host"], HOST_SNAPSHOT)

    def test_a_parent_without_a_host_may_not_claim_one(self) -> None:
        self._accept("req-bare", agent_id=COMPANION_AGENT_ID, app_id="app-1")

        resp = self._submit(parent=_parent("req-bare"))

        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.client_for_research.calls, [])

    def test_the_caller_may_not_target_itself(self) -> None:
        resp = self._submit(target=COMPANION_AGENT_ID)

        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.client_for_research.calls, [])

    def test_without_a_host_there_is_no_target(self) -> None:
        self._accept("req-bare", agent_id=COMPANION_AGENT_ID, app_id="app-1")
        bare = _parent("req-bare")
        for target in (COMPANION_AGENT_ID, "research"):
            with self.subTest(target=target):
                resp = self._submit(target=target, host=None, parent=bare)
                self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.client_for_research.calls, [])

    def test_an_agent_outside_the_host_is_still_refused(self) -> None:
        resp = self._submit(target="other")

        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.client_for_research.calls, [])

    def test_workflow_parent_is_rejected(self) -> None:
        resp = self._submit(
            parent={"kind": "workflow", "workflow_id": "wf", "run_id": "r", "task_id": "t"}
        )

        self.assertEqual(resp.status_code, 403)

    def test_relay_is_unavailable_without_a_host_secret(self) -> None:
        self.app.state.runtime_state.host_secret = None

        self.assertEqual(self._submit().status_code, 503)

class AgentProcessEndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_companion_routes_to_a_host_agent_through_the_host_relay(self) -> None:
        router = patch_companion_llm(RoutingLLMProvider("research"))
        router.start()
        self.addCleanup(router.stop)
        # One shared Postgres: every process's stores see the same rows.
        runtime_store, memory_store = build_test_stores()
        for target, store in (
            ("mash.runtime.server.PostgresRuntimeStore", runtime_store),
            ("mash.runtime.host.host.PostgresRuntimeStore", runtime_store),
            ("mash.runtime.host.host.PostgresStore", memory_store),
            ("mash.runtime.spec.PostgresStore", memory_store),
        ):
            p = patch(target, lambda _url, _store=store: _store)
            p.start()
            self.addCleanup(p.stop)

        primary_token = derive_agent_token(SECRET, "companion")
        research_token = derive_agent_token(SECRET, "research")
        # Each agent process imports the pool itself and serves one agent from it.
        primary_server = build_agent_server(
            _build_pool(), "companion", token=primary_token, host_api_url="http://host"
        )
        research_server = build_agent_server(
            _build_pool(), "research", token=research_token, host_api_url="http://host"
        )
        host_pool = _build_pool()
        host_pool.configure_agent_provider(
            _FixedAgents()
        )
        host_app = create_app(
            host_pool,
            config=MashHostConfig(
                runtime_database_url="postgresql://test/runtime",
                host_secret=SECRET,
            ),
        )
        network = _Network(
            {"host": host_app, "companion": primary_server.app, "research": research_server.app}
        )
        client_patch = patch(
            "mash.runtime.client.httpx.AsyncClient",
            functools.partial(httpx.AsyncClient, transport=network),
        )
        client_patch.start()
        self.addCleanup(client_patch.stop)

        await primary_server.runtime.open()
        await research_server.runtime.open()
        try:
            async with host_app.router.lifespan_context(host_app):
                accepted = await host_pool.submit_host_request(
                    "assistant", message="delegate", session_id="s-1", app_id="app-1", policy_id="p-1"
                )
                events = [
                    event
                    async for event in host_pool.get_client("companion").stream_response(
                        accepted["request_id"], timeout=10
                    )
                ]
                route = events[-1]["data"]["response"]["metadata"]["routed"]
                routed = [
                    event
                    async for event in host_pool.get_client("research").stream_response(
                        route["request_id"], timeout=10
                    )
                ]
                # The routed request ran in its own process, in the
                # conversation's session.
                [child] = await runtime_store.list_child_requests(accepted["request_id"])
                entries = await memory_store.read_entries("s-1")
                turn_apps = {(t["agent_id"], t["app_id"]) for t in memory_store._turns}
        finally:
            await primary_server.runtime.shutdown()
            await research_server.runtime.shutdown()

        self.assertEqual(events[-1]["event"], "request.completed")
        self.assertEqual(route["agent_id"], "research")
        self.assertEqual(routed[-1]["event"], "request.completed")
        self.assertEqual(routed[-1]["data"]["response"]["text"], "research-ok")
        self.assertEqual((child["request_id"], child["session_id"]), (route["request_id"], "s-1"))
        self.assertEqual([e["user_message"] for e in entries], ["delegate"])
        # The host copied the companion request's app onto the routed request,
        # whose entry is the only one: the companion writes none.
        self.assertEqual(turn_apps, {("research", "app-1")})


if __name__ == "__main__":
    unittest.main()
