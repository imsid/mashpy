"""workflow_runs and cancel_workflow_run: the runs a conversation started.

A request the companion routed gets both. Each acts for the request itself,
through the host relay, which reads the request's session, app and policy as
stored: an agent sees and cancels only the runs its own conversation started.
A run reports back to the conversation with an exit event when it ends.
"""

from __future__ import annotations

import json
from typing import Any, Dict

from mash.logging.trace_context import get_request_id

from .base import ToolResult

WORKFLOW_RUNS = "workflow_runs"
CANCEL_WORKFLOW_RUN = "cancel_workflow_run"


class _RunTool:
    name = ""
    description = ""
    parameters: Dict[str, Any] = {}
    requires_approval = False
    parallel_safe = True

    def __init__(self, relay: Any) -> None:
        self._relay = relay

    def to_llm_format(self) -> Dict[str, Any]:
        return {"name": self.name, "description": self.description, "input_schema": self.parameters}

    @staticmethod
    def _request_id() -> str | None:
        return get_request_id() or None


class WorkflowRunsTool(_RunTool):
    name = WORKFLOW_RUNS
    description = (
        "List the workflow runs this conversation started, newest first: each "
        "run's id, workflow, status (queued, running, waiting between ticks, "
        "completed, failed, cancelled or expired), exit reason, tick, next tick "
        "time, schedule and last output. Pass run_id for one run."
    )
    parameters = {
        "type": "object",
        "properties": {"run_id": {"type": "string", "description": "One run's id."}},
    }

    async def execute(self, args: Dict[str, Any]) -> ToolResult:
        request_id = self._request_id()
        if request_id is None:
            return ToolResult.error("workflow_runs works only inside a request")
        runs = await self._relay.list_session_runs(parent_request_id=request_id)
        run_id = str(args.get("run_id") or "").strip()
        if run_id:
            runs = [run for run in runs if run.get("run_id") == run_id]
            if not runs:
                return ToolResult.error(f"this conversation has no run '{run_id}'")
        return ToolResult.success(json.dumps({"runs": runs}, ensure_ascii=False, default=str))


class CancelWorkflowRunTool(_RunTool):
    name = CANCEL_WORKFLOW_RUN
    description = (
        "Cancel one of the workflow runs this conversation started. A waiting "
        "run ends at once; a run in the middle of a tick stops at its next "
        "step. Its cancelled exit event comes back to this conversation."
    )
    parameters = {
        "type": "object",
        "properties": {"run_id": {"type": "string", "description": "The run's id."}},
        "required": ["run_id"],
    }

    async def execute(self, args: Dict[str, Any]) -> ToolResult:
        request_id = self._request_id()
        if request_id is None:
            return ToolResult.error("cancel_workflow_run works only inside a request")
        run_id = str(args.get("run_id") or "").strip()
        if not run_id:
            return ToolResult.error("run_id is required")
        try:
            run = await self._relay.cancel_session_run(run_id, parent_request_id=request_id)
        except Exception as exc:  # noqa: BLE001 - the relay's refusal is the answer
            return ToolResult.error(str(exc))
        return ToolResult.success(json.dumps(run, ensure_ascii=False, default=str))


def workflow_run_tools(relay: Any) -> list[_RunTool]:
    return [WorkflowRunsTool(relay), CancelWorkflowRunTool(relay)]


__all__ = [
    "CANCEL_WORKFLOW_RUN",
    "CancelWorkflowRunTool",
    "WORKFLOW_RUNS",
    "WorkflowRunsTool",
    "workflow_run_tools",
]
