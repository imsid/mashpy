"""The daemon's ``/shell``: a terminal as an agent or as root, over a websocket."""

from __future__ import annotations

import asyncio
import json
import os
import re
import unittest

import websockets

from mash.sandbox.provider import SandboxEndpoint
from mash.testing.sandboxes import LocalSandboxProvider


async def read_until(ws, pattern: str, timeout: float = 10.0) -> str:
    """Terminal output until ``pattern`` matches it."""
    seen = ""

    async def read() -> None:
        nonlocal seen
        while not re.search(pattern, seen):
            chunk = await ws.recv()
            seen += chunk.decode(errors="replace") if isinstance(chunk, bytes) else chunk

    await asyncio.wait_for(read(), timeout)
    return seen


class DaemonShellTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.provider = LocalSandboxProvider()
        self.endpoint: SandboxEndpoint = await self.provider.ensure("p-1")
        os.makedirs(self.provider.workspaces("p-1") / "builder", exist_ok=True)

    async def asyncTearDown(self) -> None:
        await self.provider.close()

    def _connect(self, query: str, *, token: str | None = None):
        url = self.endpoint.base_url.replace("http://", "ws://") + f"/shell?{query}"
        return websockets.connect(
            url,
            additional_headers={"Authorization": f"Bearer {token or self.endpoint.token}"},
        )

    async def test_a_shell_without_the_token_is_refused(self) -> None:
        with self.assertRaises(websockets.exceptions.InvalidStatus):
            async with self._connect("agent=builder", token="wrong"):
                pass

    async def test_an_agent_that_never_used_the_sandbox_gets_no_shell(self) -> None:
        async with self._connect("agent=writer") as ws:
            with self.assertRaises(websockets.exceptions.ConnectionClosed):
                await ws.recv()
        self.assertEqual(ws.close_code, 4404)
        self.assertIn("has not used this sandbox", ws.close_reason)

    async def test_an_agent_shell_runs_in_its_folder_without_the_token(self) -> None:
        folder = str(self.provider.workspaces("p-1") / "builder")
        async with self._connect("agent=builder&cols=120&rows=40") as ws:
            await ws.send(b"echo \"AT=$PWD TOK=${MASH_SANDBOX_TOKEN:-none}\"; stty size; exit 3\n")
            seen = await read_until(ws, r"TOK=\S+[\s\S]*\d+ \d+")
            with self.assertRaises(websockets.exceptions.ConnectionClosed):
                while True:
                    await ws.recv()
        self.assertIn(f"AT={os.path.realpath(folder)}", seen.replace(folder, os.path.realpath(folder)))
        self.assertIn("TOK=none", seen)
        self.assertIn("40 120", seen)
        self.assertEqual((ws.close_code, ws.close_reason), (1000, "exit 3"))

    async def test_a_resize_reaches_the_terminal(self) -> None:
        async with self._connect("agent=builder") as ws:
            await ws.send(json.dumps({"resize": [100, 30]}))
            await ws.send(b"stty size\n")
            self.assertIn("30 100", await read_until(ws, r"30 100"))

    async def test_closing_at_once_ends_the_shell_and_frees_the_daemon(self) -> None:
        async with self._connect("agent=builder"):
            pass
        # The daemon's server stops only once no connection handler is left.
        await asyncio.wait_for(self.provider.stop("p-1"), 15)

    async def test_closing_the_socket_ends_the_shell(self) -> None:
        async with self._connect("root=1") as ws:
            await ws.send(b"echo PID=$$\n")
            pid = int(re.search(r"PID=(\d+)", await read_until(ws, r"PID=\d+")).group(1))
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            await asyncio.sleep(0.05)
        self.fail(f"bash {pid} still runs after the socket closed")


if __name__ == "__main__":
    unittest.main()
