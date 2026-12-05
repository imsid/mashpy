"""change_workflow_schedule: an agent edits, pauses, resumes or cancels its
conversation's schedules through the relay."""

from __future__ import annotations

import json
import unittest
from typing import Any
from unittest.mock import patch

from mash.tools.workflow_runs import ChangeWorkflowScheduleTool, schedule_changes


class _Relay:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    async def edit_session_schedule(self, schedule_id, changes, *, parent_request_id):
        self.calls.append(("edit", schedule_id, changes, parent_request_id))
        return {"schedule_id": schedule_id, **changes}

    async def change_session_schedule(self, schedule_id, action, *, parent_request_id):
        self.calls.append((action, schedule_id, parent_request_id))
        return {"schedule_id": schedule_id, "status": "paused"}


class ScheduleChangesTests(unittest.TestCase):
    def test_an_edit_names_only_what_changes(self) -> None:
        self.assertEqual(
            schedule_changes({"cron": "0 9 * * *", "until_in_seconds": 60}, now=1000.0),
            {"cron": "0 9 * * *", "until": 1060.0},
        )
        self.assertEqual(
            schedule_changes({"no_end": True, "input": {"a": 1}, "max_attempts": 2}, now=0.0),
            {"until": None, "input": {"a": 1}, "max_attempts": 2},
        )

    def test_an_empty_or_contradictory_edit_is_an_error(self) -> None:
        self.assertIsInstance(schedule_changes({}, now=0.0), str)
        self.assertIsInstance(
            schedule_changes({"no_end": True, "until_in_seconds": 60}, now=0.0), str
        )
        self.assertIsInstance(schedule_changes({"input": [1]}, now=0.0), str)


class ChangeWorkflowScheduleToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_edit_goes_to_the_edit_route_and_the_rest_to_their_action(self) -> None:
        relay = _Relay()
        tool = ChangeWorkflowScheduleTool(relay)
        with patch("mash.tools.workflow_runs.get_request_id", return_value="req-1"), \
                patch("mash.tools.workflow_runs.time.time", return_value=1000.0):
            edited = await tool.execute(
                {"schedule_id": "ms:1", "action": "edit", "cron": "0 9 * * *"}
            )
            paused = await tool.execute({"schedule_id": "ms:1", "action": "pause"})
            empty = await tool.execute({"schedule_id": "ms:1", "action": "edit"})

        self.assertEqual(json.loads(edited.content)["cron"], "0 9 * * *")
        self.assertFalse(paused.is_error)
        self.assertTrue(empty.is_error)
        self.assertEqual(
            relay.calls,
            [("edit", "ms:1", {"cron": "0 9 * * *"}, "req-1"), ("pause", "ms:1", "req-1")],
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
