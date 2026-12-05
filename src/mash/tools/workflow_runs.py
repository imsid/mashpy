"""workflow_runs, cancel_workflow_run and change_workflow_schedule: the runs
and schedules a conversation started, and edits, pauses, resumes and cancels
of its schedules.

A request the companion routed gets all three. Each acts for the request
itself, through the host relay, which reads the request's session, app and
policy as stored: an agent sees and changes only the runs and schedules its
own conversation started. A one-off run reports back to the conversation when
it ends; a schedule's run reports when it says so or fails, and the schedule
reports when it ends.
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict

from mash.logging.trace_context import get_request_id

from .base import ToolResult

WORKFLOW_RUNS = "workflow_runs"
CANCEL_WORKFLOW_RUN = "cancel_workflow_run"
CHANGE_WORKFLOW_SCHEDULE = "change_workflow_schedule"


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
        "List the workflow schedules and runs this conversation started, newest "
        "first. A schedule has its id, workflow, cron (UTC), until, status "
        "(active, paused or ended), end reason, next run time and last output. "
        "A run has its id, workflow, status (queued, running, completed, failed "
        "or cancelled), schedule id and output. Pass run_id for one run."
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
        schedules = await self._relay.list_session_schedules(parent_request_id=request_id)
        return ToolResult.success(
            json.dumps({"schedules": schedules, "runs": runs}, ensure_ascii=False, default=str)
        )


class CancelWorkflowRunTool(_RunTool):
    name = CANCEL_WORKFLOW_RUN
    description = (
        "Cancel one of the workflow runs this conversation started. A queued "
        "run ends at once; a running one stops at its next step. Cancelling a "
        "schedule's run leaves the schedule; use change_workflow_schedule to "
        "stop the schedule."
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


class ChangeWorkflowScheduleTool(_RunTool):
    name = CHANGE_WORKFLOW_SCHEDULE
    description = (
        "Edit, pause, resume or cancel one of the workflow schedules this "
        "conversation set up. Edit changes only the fields you pass: cron (5 "
        "fields, UTC), until_in_seconds (from now) or no_end, input (replaces "
        "the whole input; read the current one with workflow_runs first) and "
        "max_attempts. Pause stops it firing until it is resumed; a run in "
        "flight finishes. Resume fires it again from its next cron time. "
        "Cancel ends it for good and stops its run in flight."
    )
    parameters = {
        "type": "object",
        "properties": {
            "schedule_id": {"type": "string", "description": "The schedule's id."},
            "action": {"type": "string", "enum": ["edit", "pause", "resume", "cancel"]},
            "cron": {"type": "string", "description": "Edit: the new cron, in UTC."},
            "until_in_seconds": {
                "type": "number",
                "description": "Edit: end the schedule this many seconds from now.",
            },
            "no_end": {
                "type": "boolean",
                "description": "Edit: remove the end; the schedule runs until cancelled.",
            },
            "input": {"type": "object", "description": "Edit: the new input, whole."},
            "max_attempts": {"type": "integer", "description": "Edit: attempts per step."},
        },
        "required": ["schedule_id", "action"],
    }

    async def execute(self, args: Dict[str, Any]) -> ToolResult:
        request_id = self._request_id()
        if request_id is None:
            return ToolResult.error("change_workflow_schedule works only inside a request")
        schedule_id = str(args.get("schedule_id") or "").strip()
        action = str(args.get("action") or "").strip()
        if not schedule_id:
            return ToolResult.error("schedule_id is required")
        if action not in ("edit", "pause", "resume", "cancel"):
            return ToolResult.error("action must be edit, pause, resume or cancel")
        try:
            if action == "edit":
                changes = schedule_changes(args, now=time.time())
                if isinstance(changes, str):
                    return ToolResult.error(changes)
                schedule = await self._relay.edit_session_schedule(
                    schedule_id, changes, parent_request_id=request_id
                )
            else:
                schedule = await self._relay.change_session_schedule(
                    schedule_id, action, parent_request_id=request_id
                )
        except Exception as exc:  # noqa: BLE001 - the relay's refusal is the answer
            return ToolResult.error(str(exc))
        return ToolResult.success(json.dumps(schedule, ensure_ascii=False, default=str))


def schedule_changes(args: Dict[str, Any], *, now: float) -> Dict[str, Any] | str:
    """An edit's fields as the relay takes them, or the error to answer with.

    ``until_in_seconds`` counts from ``now``; ``no_end`` removes the end.
    """
    changes: Dict[str, Any] = {}
    if args.get("cron") is not None:
        changes["cron"] = str(args["cron"])
    if args.get("no_end") and args.get("until_in_seconds") is not None:
        return "pass until_in_seconds or no_end, not both"
    if args.get("no_end"):
        changes["until"] = None
    elif args.get("until_in_seconds") is not None:
        try:
            changes["until"] = now + float(args["until_in_seconds"])
        except (TypeError, ValueError):
            return "until_in_seconds must be a number"
    if args.get("input") is not None:
        if not isinstance(args["input"], dict):
            return "input must be an object"
        changes["input"] = args["input"]
    if args.get("max_attempts") is not None:
        changes["max_attempts"] = args["max_attempts"]
    if not changes:
        return "an edit needs cron, until_in_seconds, no_end, input or max_attempts"
    return changes


def workflow_run_tools(relay: Any) -> list[_RunTool]:
    return [
        WorkflowRunsTool(relay),
        CancelWorkflowRunTool(relay),
        ChangeWorkflowScheduleTool(relay),
    ]


__all__ = [
    "CANCEL_WORKFLOW_RUN",
    "CHANGE_WORKFLOW_SCHEDULE",
    "ChangeWorkflowScheduleTool",
    "CancelWorkflowRunTool",
    "WORKFLOW_RUNS",
    "WorkflowRunsTool",
    "workflow_run_tools",
]
