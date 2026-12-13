"""``/api/v1/sandboxes``: list, stop and shell, over a real manager and local sandboxes."""

from __future__ import annotations

import asyncio
import contextlib
import re
import unittest
from types import SimpleNamespace

import httpx
import uvicorn
import websockets
from fastapi import APIRouter, FastAPI
from fastapi.responses import JSONResponse

from mash.api.app import create_app
from mash.api.config import MashHostConfig
from mash.api.routes.common import APIError, error_payload
from mash.api.routes.sandboxes import build_sandbox_shell_router, build_sandboxes_router
from mash.policies import Policy
from mash.policies.store import PolicyStore
from mash.runtime import HostBuilder
from mash.sandbox.manager import SandboxManager
from mash.testing.runtime_fixtures import build_tool_calling_spec, metadata
from mash.testing.sandboxes import LocalSandboxProvider

KEY = "operator-key"


class _Server(uvicorn.Server):
    def capture_signals(self):  # type: ignore[override]
        return contextlib.nullcontext()


async def read_until(ws, pattern: str, timeout: float = 10.0) -> str:
    seen = ""

    async def read() -> None:
        nonlocal seen
        while not re.search(pattern, seen):
            chunk = await ws.recv()
            seen += chunk.decode(errors="replace") if isinstance(chunk, bytes) else chunk

    await asyncio.wait_for(read(), timeout)
    return seen


class SandboxAdminTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.provider = LocalSandboxProvider()
        self.manager = SandboxManager(self.provider)
        self.policies = PolicyStore("postgresql://test/runtime")
        await self.policies.put("p-1", Policy())
        await self.policies.put("p-off", Policy(sandbox=False))
        host = SimpleNamespace(
            get_sandboxes=lambda: self.manager, get_policy_store=lambda: self.policies
        )
        app = FastAPI()
        app.add_exception_handler(
            APIError,
            lambda _, exc: JSONResponse(
                status_code=exc.status_code, content=error_payload(exc.code, exc.message)
            ),
        )
        api = APIRouter(prefix="/api/v1")
        api.include_router(build_sandboxes_router())
        app.include_router(api)
        app.include_router(build_sandbox_shell_router("/api/v1"))
        app.state.runtime_state = SimpleNamespace(host=host, api_key=KEY)
        self.server = _Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
        self.task = asyncio.create_task(self.server.serve())
        while not self.server.started:
            await asyncio.sleep(0.01)
        port = self.server.servers[0].sockets[0].getsockname()[1]
        self.base = f"127.0.0.1:{port}"
        self.http = httpx.AsyncClient(base_url=f"http://{self.base}", timeout=30)

    async def asyncTearDown(self) -> None:
        await self.http.aclose()
        self.server.should_exit = True
        await self.task
        await self.manager.close()

    def _shell(self, policy_id: str, query: str, key: str = KEY):
        return websockets.connect(
            f"ws://{self.base}/api/v1/sandboxes/{policy_id}/shell?{query}",
            additional_headers={"Authorization": f"Bearer {key}"},
        )

    async def test_lists_sandboxes_with_their_use(self) -> None:
        await self.manager.exec("p-1", agent_id="builder", command="true", timeout=10)

        response = await self.http.get("/api/v1/sandboxes")

        self.assertEqual(response.status_code, 200)
        [row] = response.json()["data"]
        self.assertEqual(
            {k: row[k] for k in ("policy_id", "running", "in_flight")},
            {"policy_id": "p-1", "running": True, "in_flight": 0},
        )
        self.assertIsInstance(row["idle_seconds"], float)

    async def test_stop_keeps_the_files_and_waits_for_calls_in_flight(self) -> None:
        await self.manager.exec("p-1", agent_id="builder", command="echo kept > a.txt", timeout=10)

        async with self.manager.hold("p-1"):
            busy = await self.http.post("/api/v1/sandboxes/p-1/stop")
        self.assertEqual(busy.status_code, 409)
        self.assertEqual(busy.json()["error"]["code"], "SANDBOX_BUSY")

        stopped = await self.http.post("/api/v1/sandboxes/p-1/stop")
        self.assertEqual(stopped.status_code, 200)
        self.assertEqual(self.manager.running(), [])
        self.assertEqual(self.provider.stop_calls, ["p-1"])
        result = await self.manager.exec("p-1", agent_id="builder", command="cat a.txt", timeout=10)
        self.assertEqual(result["output"], "kept")

    async def test_a_shell_runs_through_the_host_and_holds_the_sandbox(self) -> None:
        await self.manager.exec("p-1", agent_id="builder", command="true", timeout=10)
        await self.manager.stop("p-1")

        async with self._shell("p-1", "agent=builder") as ws:
            await ws.send(b"echo HI-$((1+1))\n")
            await read_until(ws, r"HI-2")
            self.assertEqual(self.manager.activity("p-1")[0], 1)
            await ws.send(b"exit 4\n")
            with self.assertRaises(websockets.exceptions.ConnectionClosed):
                while True:
                    await ws.recv()
        self.assertEqual((ws.close_code, ws.close_reason), (1000, "exit 4"))
        await asyncio.sleep(0.1)
        self.assertEqual(self.manager.activity("p-1")[0], 0)

    async def test_the_daemon_reason_reaches_the_operator(self) -> None:
        async with self._shell("p-1", "agent=writer") as ws:
            with self.assertRaises(websockets.exceptions.ConnectionClosed):
                await ws.recv()
        self.assertEqual(ws.close_code, 4404)
        self.assertIn("has not used this sandbox", ws.close_reason)

    async def test_a_shell_needs_the_key_a_policy_and_a_sandbox(self) -> None:
        with self.assertRaises(websockets.exceptions.InvalidStatus):
            async with self._shell("p-1", "root=1", key="wrong"):
                pass
        for policy_id, code in (("p-none", 4404), ("p-off", 4403)):
            async with self._shell(policy_id, "root=1") as ws:
                with self.assertRaises(websockets.exceptions.ConnectionClosed):
                    await ws.recv()
            self.assertEqual(ws.close_code, code, policy_id)
        self.assertEqual(self.provider.ensure_calls, [])


class ShellSettingTests(unittest.TestCase):
    def _paths(self, config: MashHostConfig) -> set[str]:
        spec = build_tool_calling_spec(agent_id="primary", tool_name="noop", arguments={})
        host = HostBuilder().agent(spec, metadata=metadata()).build()
        return {getattr(route, "path", "") for route in create_app(host, config=config).routes}

    def test_the_shell_route_exists_only_when_set(self) -> None:
        shell = "/api/v1/sandboxes/{policy_id}/shell"
        self.assertNotIn(shell, self._paths(MashHostConfig(sandbox_shell=False)))
        self.assertIn(shell, self._paths(MashHostConfig(sandbox_shell=True)))
        self.assertIn("/api/v1/sandboxes", self._paths(MashHostConfig(sandbox_shell=False)))

    def test_the_setting_reads_the_environment(self) -> None:
        from unittest.mock import patch

        with patch.dict("os.environ", {"MASH_SANDBOX_SHELL": "1"}):
            self.assertTrue(MashHostConfig().resolved_sandbox_shell())
        with patch.dict("os.environ", {"MASH_SANDBOX_SHELL": ""}):
            self.assertFalse(MashHostConfig().resolved_sandbox_shell())


if __name__ == "__main__":
    unittest.main()
