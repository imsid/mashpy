"""cancel_and_wait stops a task even when one of its queries drops a cancel."""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import patch

from mash.storage import tasks as tasks_module
from mash.storage.tasks import cancel_and_wait


class CancelAndWaitTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_dropped_cancel_is_sent_again(self) -> None:
        dropped = 0

        async def follows() -> None:
            nonlocal dropped
            while True:
                try:
                    await asyncio.sleep(60)
                except asyncio.CancelledError:
                    if dropped == 2:
                        raise
                    dropped += 1

        async def fails() -> None:
            try:
                await asyncio.sleep(60)
            finally:
                raise RuntimeError("cleanup failed")

        async def ended() -> None:
            return None

        tasks = [asyncio.create_task(c()) for c in (follows, fails, ended)]
        await asyncio.sleep(0)
        with patch.object(tasks_module, "RECANCEL_SECONDS", 0.01):
            await asyncio.wait_for(cancel_and_wait(tasks), 5)

        self.assertTrue(all(task.done() for task in tasks))
        self.assertTrue(tasks[0].cancelled())
        self.assertEqual(dropped, 2)

    async def test_no_tasks_is_nothing_to_wait_for(self) -> None:
        await cancel_and_wait([])


if __name__ == "__main__":
    unittest.main()
