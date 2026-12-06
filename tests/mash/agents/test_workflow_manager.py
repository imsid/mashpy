"""The workflow manager: its tools, its prompt, and its turns in a conversation."""

from __future__ import annotations

import json
import time
import unittest
from typing import Any

from mash.agents.workflow_manager import WORKFLOW_MANAGER_AGENT_ID, WorkflowManagerSpec
from mash.agents.workflow_manager.tools import ComposeWorkflowTool, ManageWorkflowTool
from mash.logging.trace_context import bound_loop_index, bound_request_id
from mash.runtime import HostBuilder
from mash.runtime.client import WorkflowInputError
from mash.testing.runtime_fixtures import RoutingLLMProvider, build_spec, metadata
from tests.mash.agents.test_companion_route import (
    RouteTestCase,
    ScriptedManagerLLM,
    _digest_workflow,
    _workflow,
)


class _Access:
    def __init__(self) -> None:
        self.workflows = {"import": _workflow(), "digest": _digest_workflow()}

    def members(self) -> dict[str, Any]:
        return {"agents": ["builder", WORKFLOW_MANAGER_AGENT_ID], "workflows": list(self.workflows)}

    def get_workflow(self, workflow_id: str) -> Any:
        return self.workflows.get(workflow_id)


class _Relay:
    def __init__(self, *, refuse_input: bool = False) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.refuse_input = refuse_input

    async def post_workflow_run(self, workflow_id: str, **kw: Any) -> dict[str, Any]:
        self.calls.append(("run", {"workflow_id": workflow_id, **kw}))
        if self.refuse_input:
            raise WorkflowInputError([{"loc": ["csv_path"], "msg": "Field required"}])
        return {"run_id": "r-1", "workflow_id": workflow_id, "status": "queued"}

    async def post_workflow_schedule(self, workflow_id: str, **kw: Any) -> dict[str, Any]:
        self.calls.append(("schedule", {"workflow_id": workflow_id, **kw}))
        return {"schedule_id": "s-1", "workflow_id": workflow_id, "status": "active"}

    async def post_composed_run(self, definition: dict[str, Any], **kw: Any) -> dict[str, Any]:
        self.calls.append(("composed", {"definition": definition, **kw}))
        return {"run_id": "r-2", "workflow_id": definition["workflow_id"], "status": "queued"}

    async def change_session_schedule(self, schedule_id: str, action: str, **kw: Any) -> dict[str, Any]:
        self.calls.append((action, {"schedule_id": schedule_id, **kw}))
        return {"schedule_id": schedule_id, "status": "paused"}


async def _call(tool: Any, args: dict[str, Any], *, step: int = 0) -> Any:
    with bound_request_id("req-1"), bound_loop_index(step):
        return await tool.execute(args)


class ManageWorkflowToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_starts_a_member_workflow_for_the_request(self) -> None:
        relay = _Relay()
        result = await _call(
            ManageWorkflowTool(relay, _Access()),
            {"action": "run", "workflow_id": "import", "input": {"csv_path": "/a.csv"}},
        )

        self.assertFalse(result.is_error, result.content)
        self.assertEqual(json.loads(result.content)["run"]["run_id"], "r-1")
        [(kind, call)] = relay.calls
        self.assertEqual(kind, "run")
        self.assertEqual(call["parent_request_id"], "req-1")
        self.assertEqual(call["workflow_input"], {"csv_path": "/a.csv"})
        self.assertTrue(call["dedup_key"].startswith("req-1-"))

    async def test_the_same_call_in_the_same_step_gets_the_same_key(self) -> None:
        relay = _Relay()
        tool = ManageWorkflowTool(relay, _Access())
        args = {"action": "run", "workflow_id": "import", "input": {"csv_path": "/a.csv"}}

        await _call(tool, args, step=1)
        await _call(tool, args, step=1)
        await _call(tool, args, step=2)

        keys = [call["dedup_key"] for _, call in relay.calls]
        self.assertEqual(keys[0], keys[1])
        self.assertNotEqual(keys[0], keys[2])

    async def test_run_with_cron_schedules_the_workflow(self) -> None:
        relay = _Relay()
        before = time.time()
        result = await _call(
            ManageWorkflowTool(relay, _Access()),
            {
                "action": "run", "workflow_id": "digest", "input": {"topic": "art"},
                "cron": "0 7 * * *", "until_in_seconds": 3600, "run_now": True,
            },
        )

        self.assertEqual(json.loads(result.content)["schedule"]["schedule_id"], "s-1")
        [(kind, call)] = relay.calls
        self.assertEqual(kind, "schedule")
        self.assertEqual((call["cron"], call["run_now"]), ("0 7 * * *", True))
        self.assertGreaterEqual(call["until"], before + 3600)

    async def test_refusals_are_error_results(self) -> None:
        tool = ManageWorkflowTool(_Relay(refuse_input=True), _Access())

        unknown = await _call(tool, {"action": "run", "workflow_id": "nope"})
        refused = await _call(tool, {"action": "run", "workflow_id": "import", "input": {}})
        no_schedule = await _call(tool, {"action": "pause"})
        bad_action = await _call(tool, {"action": "explode"})

        self.assertTrue(unknown.is_error)
        self.assertIn("not one of the host's workflows: import, digest", unknown.content)
        self.assertTrue(refused.is_error)
        self.assertIn("the input was refused", refused.content)
        self.assertIn("csv_path", refused.content)
        self.assertEqual(no_schedule.content, "pause needs schedule_id")
        self.assertTrue(bad_action.is_error)

    async def test_pause_goes_to_the_relay(self) -> None:
        relay = _Relay()
        result = await _call(
            ManageWorkflowTool(relay, _Access()), {"action": "pause", "schedule_id": "sch-1"}
        )
        self.assertFalse(result.is_error)
        self.assertEqual(relay.calls, [("pause", {"schedule_id": "sch-1", "parent_request_id": "req-1"})])


class ComposeWorkflowToolTests(unittest.IsolatedAsyncioTestCase):
    def _args(self, **overrides: Any) -> dict[str, Any]:
        args = {
            "name": "Statement Import",
            "steps": [{"kind": "code", "step_id": "load", "code_ref": "import/load"}],
            "input_schema": {
                "type": "object",
                "properties": {"csv_path": {"type": "string", "description": "The CSV file."}},
                "required": ["csv_path"],
            },
            "input": {"csv_path": "/a.csv"},
            "max_attempts": 2,
        }
        return {**args, **overrides}

    async def test_a_checked_workflow_runs_once(self) -> None:
        relay = _Relay()
        result = await _call(ComposeWorkflowTool(relay, _Access()), self._args())

        self.assertFalse(result.is_error, result.content)
        [(kind, call)] = relay.calls
        self.assertEqual(kind, "composed")
        self.assertEqual(call["definition"]["workflow_id"], "composed-statement-import")
        self.assertEqual(
            call["definition"]["steps"],
            [{"kind": "code", "step_id": "load", "workflow_id": "import"}],
        )
        self.assertEqual((call["workflow_input"], call["max_attempts"]), ({"csv_path": "/a.csv"}, 2))

    async def test_missing_input_and_bad_definitions_are_error_results(self) -> None:
        relay = _Relay()
        tool = ComposeWorkflowTool(relay, _Access())

        missing = await _call(tool, self._args(input={}))
        unknown_ref = await _call(
            tool, self._args(steps=[{"kind": "code", "step_id": "x", "code_ref": "nope/x"}])
        )
        manager_step = await _call(
            tool,
            self._args(
                steps=[
                    {
                        "kind": "agent", "step_id": "ask", "agent_id": WORKFLOW_MANAGER_AGENT_ID,
                        "instruction": "do it",
                        "output_schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
                    }
                ]
            ),
        )

        self.assertIn("csv_path (The CSV file.)", missing.content)
        self.assertIn("names no registered code step", unknown_ref.content)
        self.assertTrue(manager_step.is_error)
        self.assertEqual(relay.calls, [])


class PromptTests(unittest.TestCase):
    def test_the_prompt_lists_the_workflows_with_inputs_and_the_other_agents(self) -> None:
        host = (
            HostBuilder()
            .agent(build_spec(agent_id="builder"), metadata=metadata())
            .workflow(_workflow())
            .build()
        )
        spec = host.get_registered_agent_spec(WORKFLOW_MANAGER_AGENT_ID)
        self.assertIsInstance(spec, WorkflowManagerSpec)

        prompt = spec.build_agent_config().system_prompt

        self.assertIn("WORKFLOWS\n- import | Import: Imports a CSV of transactions.", prompt)
        self.assertIn('"csv_path"', prompt)
        self.assertIn("AGENTS (for composed agent steps)\n- builder | Research:", prompt)
        self.assertNotIn(f"- {WORKFLOW_MANAGER_AGENT_ID} |", prompt)
        self.assertIn("CODE STEPS (for composed code steps)\n- import/load:", prompt)
        self.assertEqual(prompt, spec.build_agent_config().system_prompt)


class ManagerTurnTests(RouteTestCase):
    async def test_a_run_started_in_the_conversation_reports_back_to_it(self) -> None:
        def plan(message: str, results: list[str]):
            if message.startswith("Workflow 'import'"):
                return ("text", "The import loaded 6 rows.")
            if not results:
                return (
                    "tool", "manage_workflow",
                    {"action": "run", "workflow_id": "import", "input": {"csv_path": "/x.csv"}},
                )
            run_id = json.loads(results[0])["run"]["run_id"]
            return ("text", f"Started import as run {run_id}.")

        manager = ScriptedManagerLLM(plan)
        await self._host(
            RoutingLLMProvider(WORKFLOW_MANAGER_AGENT_ID), workflows=True, manager=manager
        )

        _, route, routed = await self._route("import /x.csv")

        self.assertEqual(route["agent_id"], WORKFLOW_MANAGER_AGENT_ID)
        text = routed["response"]["text"]
        run_id = text.removeprefix("Started import as run ").removesuffix(".")
        run = await self._ended_run(run_id)
        self.assertEqual(run.status, "completed")
        self.assertEqual(
            (run.origin_session_id, run.app_id, run.policy_id), ("s-1", "app-1", "p-1")
        )
        record = await self._closed_event(f"run:{run_id}:exit")
        self.assertEqual(record.response["text"], "The import loaded 6 rows.")
        entries = await self.memory.read_entries("s-1")
        self.assertEqual(
            [(e["agent_id"], e["agent_response"]) for e in entries],
            [
                (WORKFLOW_MANAGER_AGENT_ID, text),
                (WORKFLOW_MANAGER_AGENT_ID, "The import loaded 6 rows."),
            ],
        )
        # The companion made one call, for the user's message; the exit went
        # to the manager by code.
        self.assertEqual(len(self.provider.requests), 1)

    async def test_the_manager_schedules_a_registered_workflow_and_pauses_it(self) -> None:
        def plan(message: str, results: list[str]):
            if message == "every morning at 7":
                if not results:
                    return (
                        "tool", "manage_workflow",
                        {"action": "run", "workflow_id": "digest", "input": {"topic": "art"},
                         "cron": "0 7 * * *"},
                    )
                return ("text", "Scheduled.")
            if not results:
                return ("tool", "manage_workflow", {"action": "list"})
            if len(results) == 1:
                schedule_id = json.loads(results[0])["schedules"][0]["schedule_id"]
                return ("tool", "manage_workflow", {"action": "pause", "schedule_id": schedule_id})
            return ("text", "Paused.")

        await self._host(
            RoutingLLMProvider(WORKFLOW_MANAGER_AGENT_ID),
            workflows=True,
            manager=ScriptedManagerLLM(plan),
        )

        await self._route("every morning at 7")
        service = self.host.get_workflow_service()
        [schedule] = await service.list_schedules(origin_session_id="s-1")
        self.assertEqual((schedule.workflow_id, schedule.cron), ("digest", "0 7 * * *"))
        self.assertEqual(schedule.workflow_input, {"topic": "art"})

        _, _, routed = await self._route("pause it")

        self.assertEqual(routed["response"]["text"], "Paused.")
        paused = await service.get_schedule(schedule.schedule_id)
        self.assertEqual(paused.status, "paused")


if __name__ == "__main__":
    unittest.main()
