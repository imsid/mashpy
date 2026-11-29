"""AgentProcessProvider with real ``mash agent serve`` children.

The children run their own runtime against a real Postgres, so these tests
skip when one is not reachable (``MASH_REAL_DATABASE_URL``).
"""

from __future__ import annotations

import asyncio
import os
import signal
import unittest
import uuid

from mash.runtime.client import AgentClient
from mash.runtime.host.processes import STATUS_RUNNING, AgentProcessProvider, _Child
from mash.testing.runtime_fixtures import TEST_IDENTITY

try:
    import psycopg
except ImportError:  # pragma: no cover - dependency missing
    psycopg = None

HOST_APP = "tests.mash.runtime.process_host:build_host"


def _database_url() -> str:
    url = os.environ.get(
        "MASH_REAL_DATABASE_URL", "postgresql://postgres:postgres@127.0.0.1:5432/mash"
    )
    if psycopg is None:
        raise unittest.SkipTest("psycopg is not installed")
    try:
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute("SELECT 1")
    except Exception as exc:  # pragma: no cover - depends on local postgres
        raise unittest.SkipTest(f"Postgres unavailable: {exc}") from exc
    return url


class ChildEnvironmentTests(unittest.TestCase):
    def test_child_gets_the_host_environment_without_host_only_secrets(self) -> None:
        provider = AgentProcessProvider(
            host_app=HOST_APP,
            host_id="boot-1",
            host_secret="secret",
            host_api_url="http://127.0.0.1:1",
            environ={
                "MASH_HOST_SECRET": "secret",
                "MASH_API_KEY": "api-key",
                "GEMINI_API_KEY": "provider-key",
            },
        )

        env = provider._env(_Child(agent_id="a", port=1, token="agent-token"))

        self.assertNotIn("MASH_HOST_SECRET", env)
        self.assertNotIn("MASH_API_KEY", env)
        self.assertEqual(env["GEMINI_API_KEY"], "provider-key")
        self.assertEqual(env["MASH_AGENT_TOKEN"], "agent-token")
        # The child builds the host under the serving host's id.
        self.assertEqual(env["MASH_HOST_ID"], "boot-1")


class AgentProcessProviderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.agent_id = f"proc-{uuid.uuid4().hex[:8]}"
        self.environ = {
            **os.environ,
            "MASH_DATABASE_URL": _database_url(),
            "TEST_PROCESS_AGENT_ID": self.agent_id,
            "TEST_PROCESS_DELAY": "3",
        }
        self.provider = AgentProcessProvider(
            host_app=HOST_APP,
            host_id="boot-1",
            host_secret="secret",
            host_api_url="http://127.0.0.1:1",
            environ=self.environ,
            health_timeout=90,
        )

    async def asyncTearDown(self) -> None:
        await self.provider.close()

    async def _kill_and_wait_for_restart(self) -> None:
        os.kill(self.provider._children[self.agent_id].process.pid, signal.SIGKILL)
        await self._wait_for(lambda status: status != STATUS_RUNNING)
        await self._wait_for(lambda status: status == STATUS_RUNNING)

    async def _wait_for(self, condition) -> None:
        for _ in range(900):
            if condition(self.provider.status(self.agent_id)):
                return
            await asyncio.sleep(0.1)
        self.fail(f"agent status stayed {self.provider.status(self.agent_id)}")

    async def test_spawns_a_child_and_restarts_it_on_the_same_port(self) -> None:
        endpoint = await self.provider.ensure(self.agent_id)
        client = AgentClient(endpoint.base_url, self.agent_id, token=endpoint.token)
        self.assertEqual((await client.health())["agent_id"], self.agent_id)

        await self._kill_and_wait_for_restart()

        self.assertEqual(await self.provider.ensure(self.agent_id), endpoint)
        self.assertEqual((await client.health())["agent_id"], self.agent_id)

    async def test_a_pending_request_finishes_after_the_child_is_killed(self) -> None:
        endpoint = await self.provider.ensure(self.agent_id)
        client = AgentClient(endpoint.base_url, self.agent_id, token=endpoint.token)
        request_id = await client.post_request("hello", session_id="s-1", **TEST_IDENTITY)
        await asyncio.sleep(1.0)  # the model call is in flight

        await self._kill_and_wait_for_restart()

        events = [event async for event in client.stream_response(request_id, timeout=60)]
        self.assertEqual(events[-1]["event"], "request.completed")
        self.assertEqual(events[-1]["data"]["response"]["text"], "process-ok")

    async def test_stop_ends_the_child(self) -> None:
        await self.provider.ensure(self.agent_id)
        process = self.provider._children[self.agent_id].process

        await self.provider.stop(self.agent_id)

        self.assertIsNotNone(process.returncode)
        self.assertIsNone(self.provider.status(self.agent_id))


if __name__ == "__main__":
    unittest.main()


class RecoveryOwnershipTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_recovered_request_waits_for_its_own_agent(self) -> None:
        owner = f"proc-{uuid.uuid4().hex[:8]}"
        sibling = f"proc-{uuid.uuid4().hex[:8]}"
        database_url = _database_url()
        provider = AgentProcessProvider(
            host_app=HOST_APP,
            host_id="boot-1",
            host_secret="secret",
            host_api_url="http://127.0.0.1:1",
            environ={
                **os.environ,
                "MASH_DATABASE_URL": database_url,
                "TEST_PROCESS_AGENT_ID": f"{owner},{sibling}",
                "TEST_PROCESS_DELAY": "3",
            },
            health_timeout=90,
        )
        self.addAsyncCleanup(provider.close)
        endpoint = await provider.ensure(owner)
        await provider.ensure(sibling)
        client = AgentClient(endpoint.base_url, owner, token=endpoint.token)
        request_id = await client.post_request("hello", session_id="s-1", **TEST_IDENTITY)
        await asyncio.sleep(1.0)  # the model call is in flight
        await provider.stop(owner)

        # Only the sibling is running. Restarting it runs its recovery, which
        # must leave the owner's request alone.
        def _state() -> tuple[str, int]:
            with psycopg.connect(database_url, autocommit=True) as conn:
                status = conn.execute(
                    "SELECT status FROM runtime_request WHERE request_id = %s",
                    (request_id,),
                ).fetchone()[0]
                count = conn.execute(
                    "SELECT count(*) FROM runtime_event_log WHERE request_id = %s",
                    (request_id,),
                ).fetchone()[0]
            return status, count

        before = _state()
        await provider.stop(sibling)
        await provider.ensure(sibling)
        await asyncio.sleep(2.0)
        self.assertEqual(before[0], "running")
        self.assertEqual(_state(), before)

        endpoint = await provider.ensure(owner)
        client = AgentClient(endpoint.base_url, owner, token=endpoint.token)
        events = [event async for event in client.stream_response(request_id, timeout=60)]
        self.assertEqual(events[-1]["event"], "request.completed")
        self.assertEqual(events[-1]["data"]["response"]["text"], "process-ok")


class EnableDisableTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_request_in_flight_finishes_after_the_agent_is_enabled_again(self) -> None:
        from unittest.mock import patch

        from mash.runtime.host.host import AgentDisabledError
        from tests.mash.runtime.process_host import build_host

        agent_id = f"proc-{uuid.uuid4().hex[:8]}"
        environ = {
            **os.environ,
            "MASH_DATABASE_URL": _database_url(),
            "TEST_PROCESS_AGENT_ID": agent_id,
            "TEST_PROCESS_DELAY": "3",
        }
        with patch.dict(os.environ, {"TEST_PROCESS_AGENT_ID": agent_id}):
            host = build_host()
        host.configure_runtime_database_url("postgresql://test/runtime")
        host.configure_agent_provider(
            AgentProcessProvider(
                host_app=HOST_APP,
                host_id="boot-1",
                host_secret="secret",
                host_api_url="http://127.0.0.1:1",
                environ=environ,
                health_timeout=90,
                stop_timeout=3,
            )
        )
        await host.start()
        try:
            request_id = await host.get_client(agent_id).post_request(
                "hello", session_id="s-1", **TEST_IDENTITY
            )
            await asyncio.sleep(1.0)  # the model call is in flight

            await host.disable_agent(agent_id)
            self.assertEqual(host.agent_status(agent_id), "disabled")
            with self.assertRaises(AgentDisabledError):
                host.get_client(agent_id)

            await host.enable_agent(agent_id)
            client = host.get_client(agent_id)
            events = [event async for event in client.stream_response(request_id, timeout=60)]
        finally:
            await host.close()

        self.assertEqual(events[-1]["event"], "request.completed")
        self.assertEqual(events[-1]["data"]["response"]["text"], "process-ok")
