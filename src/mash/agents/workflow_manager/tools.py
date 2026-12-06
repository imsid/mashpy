"""manage_workflow and compose_workflow: the workflow manager's tools.

Both act for the manager's own request through the host's workflow relay,
which reads the request's session, app and policy as stored: the manager
starts, sees and changes only its own conversation's runs and schedules. A
run reports back to the conversation when it ends; a schedule's run reports
when it says so or fails, and the schedule reports when it ends.

Every action is plain code. A refusal (an input the workflow's model rejects,
a definition the host refuses, an unknown id) is the tool's error result, so
the model can fix the call or ask the user.

A run or schedule is started with a dedup key from the request, the model
step and the call's arguments, so a recovered request that makes the same
call gets back what it started instead of starting another.
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any, Dict

from mash.logging.trace_context import get_loop_index, get_request_id
from mash.runtime.client import WorkflowDefinitionRefusedError, WorkflowInputError
from mash.tools.base import ToolResult

from .compose import ComposeError, check_plan, code_step_refs, composed_plan, missing_fields

MANAGE_WORKFLOW = "manage_workflow"
COMPOSE_WORKFLOW = "compose_workflow"

ACTIONS = ("run", "list", "pause", "resume", "edit", "cancel")


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _dedup_key(request_id: str, args: Dict[str, Any]) -> str:
    """The key of one start: the request, the model step and the call's arguments."""
    digest = hashlib.sha256(
        _dump({"step": get_loop_index(), "args": args}).encode("utf-8")
    ).hexdigest()[:16]
    return f"{request_id}-{digest}"


def _input_errors(exc: WorkflowInputError) -> str:
    return "the input was refused: " + _dump(exc.errors)


class _WorkflowTool:
    name = ""
    description = ""
    parameters: Dict[str, Any] = {}
    requires_approval = False
    parallel_safe = True

    def __init__(self, relay: Any, access: Any) -> None:
        self._relay = relay
        self._access = access

    def to_llm_format(self) -> Dict[str, Any]:
        return {"name": self.name, "description": self.description, "input_schema": self.parameters}

    def _workflow_ids(self) -> list[str]:
        return [str(w) for w in (self._access.members().get("workflows") or [])]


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


class ManageWorkflowTool(_WorkflowTool):
    name = MANAGE_WORKFLOW
    description = (
        "Run one of the host's workflows, or list, pause, resume, edit or cancel "
        "this conversation's runs and schedules.\n"
        "- run: workflow_id and input. Add cron (5 fields, UTC) to run it on a "
        "schedule, with until_in_seconds for its end and run_now to start the first "
        "run at once. Returns the run or schedule; it reports back here when it ends.\n"
        "- list: this conversation's schedules and runs, newest first, with status "
        "and output. Pass run_id for one run.\n"
        "- pause, resume: schedule_id.\n"
        "- edit: schedule_id and only the fields that change: cron, "
        "until_in_seconds or no_end, input (the whole new input; list first to read "
        "the current one), max_attempts.\n"
        "- cancel: run_id to cancel a run, or schedule_id to end a schedule for good."
    )
    parameters = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": list(ACTIONS)},
            "workflow_id": {"type": "string", "description": "run: the workflow."},
            "input": {
                "type": "object",
                "description": "run: the workflow's input. edit: the schedule's new input, whole.",
            },
            "cron": {"type": "string", "description": "run, edit: 5-field cron in UTC."},
            "until_in_seconds": {
                "type": "number",
                "description": "run, edit: end the schedule this many seconds from now.",
            },
            "run_now": {
                "type": "boolean",
                "description": "run with cron: start the first run at once.",
            },
            "no_end": {
                "type": "boolean",
                "description": "edit: remove the end; the schedule runs until cancelled.",
            },
            "max_attempts": {
                "type": "integer",
                "description": "run, edit: how many times a failing step is tried, 1 to 5.",
            },
            "run_id": {"type": "string", "description": "list, cancel: one run."},
            "schedule_id": {
                "type": "string",
                "description": "pause, resume, edit, cancel: the schedule.",
            },
        },
        "required": ["action"],
    }

    async def execute(self, args: Dict[str, Any]) -> ToolResult:
        request_id = get_request_id()
        if not request_id:
            return ToolResult.error("manage_workflow works only inside a request")
        action = str(args.get("action") or "").strip()
        if action not in ACTIONS:
            return ToolResult.error(f"action must be one of {', '.join(ACTIONS)}")
        try:
            if action == "run":
                return await self._run(request_id, args)
            if action == "list":
                return await self._list(request_id, args)
            if action == "cancel" and args.get("run_id"):
                run = await self._relay.cancel_session_run(
                    str(args["run_id"]), parent_request_id=request_id
                )
                return ToolResult.success(_dump(run))
            schedule_id = str(args.get("schedule_id") or "").strip()
            if not schedule_id:
                return ToolResult.error(f"{action} needs schedule_id")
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
            return ToolResult.success(_dump(schedule))
        except WorkflowInputError as exc:
            return ToolResult.error(_input_errors(exc))
        except Exception as exc:  # noqa: BLE001 - the relay's refusal is the answer
            return ToolResult.error(str(exc))

    async def _run(self, request_id: str, args: Dict[str, Any]) -> ToolResult:
        workflow_id = str(args.get("workflow_id") or "").strip()
        known = self._workflow_ids()
        if workflow_id not in known:
            names = ", ".join(known) or "none"
            return ToolResult.error(
                f"'{workflow_id}' is not one of the host's workflows: {names}"
            )
        workflow_input = args.get("input") or {}
        if not isinstance(workflow_input, dict):
            return ToolResult.error("input must be an object")
        attempts = args.get("max_attempts")
        max_attempts = min(5, max(1, int(attempts))) if isinstance(attempts, int) else 1
        dedup_key = _dedup_key(request_id, args)
        cron = str(args.get("cron") or "").strip()
        if cron:
            until_in = args.get("until_in_seconds")
            try:
                schedule = await self._relay.post_workflow_schedule(
                    workflow_id,
                    parent_request_id=request_id,
                    workflow_input=workflow_input,
                    cron=cron,
                    until=time.time() + float(until_in) if until_in else None,
                    run_now=bool(args.get("run_now")),
                    max_attempts=max_attempts,
                    dedup_key=dedup_key,
                )
            except WorkflowDefinitionRefusedError as exc:
                return ToolResult.error(str(exc))
            return ToolResult.success(_dump({"schedule": schedule}))
        run = await self._relay.post_workflow_run(
            workflow_id,
            parent_request_id=request_id,
            workflow_input=workflow_input,
            max_attempts=max_attempts,
            dedup_key=dedup_key,
        )
        return ToolResult.success(_dump({"run": run}))

    async def _list(self, request_id: str, args: Dict[str, Any]) -> ToolResult:
        runs = await self._relay.list_session_runs(parent_request_id=request_id)
        run_id = str(args.get("run_id") or "").strip()
        if run_id:
            runs = [run for run in runs if run.get("run_id") == run_id]
            if not runs:
                return ToolResult.error(f"this conversation has no run '{run_id}'")
            return ToolResult.success(_dump({"runs": runs}))
        schedules = await self._relay.list_session_schedules(parent_request_id=request_id)
        return ToolResult.success(_dump({"schedules": schedules, "runs": runs}))


_STEP = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": ["agent", "sandbox", "code"]},
        "step_id": {"type": "string"},
        "agent_id": {"type": "string", "description": "agent: the host agent that runs it."},
        "instruction": {
            "type": "string",
            "description": "agent: what the step must find or produce.",
        },
        "code": {"type": "string", "description": "sandbox: the Python 3 program."},
        "code_ref": {"type": "string", "description": "code: workflow_id/step_id."},
        "input_schema": {"type": "object", "description": "JSON Schema of the step's input."},
        "output_schema": {
            "type": "object",
            "description": "JSON Schema of the step's output; agent and sandbox steps need one.",
        },
    },
    "required": ["kind", "step_id"],
}


class ComposeWorkflowTool(_WorkflowTool):
    name = COMPOSE_WORKFLOW
    description = (
        "Write a workflow from the host's agents, sandbox steps and code steps, "
        "check it, and run it once or on a schedule. Returns the run or schedule; "
        "it reports back here when it ends. A refused workflow comes back as the "
        "error, to fix and call again."
    )
    parameters = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Short lowercase slug, e.g. tv-price-watch."},
            "steps": {"type": "array", "items": _STEP},
            "input_schema": {
                "type": "object",
                "description": "JSON Schema of the workflow's input.",
            },
            "input": {"type": "object", "description": "The workflow's input."},
            "cron": {
                "type": "string",
                "description": "5-field cron in UTC, to run on a schedule; omit to run once.",
            },
            "until_in_seconds": {
                "type": "number",
                "description": "End the schedule this many seconds from now.",
            },
            "run_now": {"type": "boolean", "description": "Start the first scheduled run at once."},
            "max_attempts": {
                "type": "integer",
                "description": "How many times a failing step is tried, 1 to 5.",
            },
        },
        "required": ["name", "steps"],
    }

    def _agent_ids(self) -> list[str]:
        from . import WORKFLOW_MANAGER_AGENT_ID

        agents = self._access.members().get("agents") or []
        return [str(a) for a in agents if str(a) != WORKFLOW_MANAGER_AGENT_ID]

    async def execute(self, args: Dict[str, Any]) -> ToolResult:
        request_id = get_request_id()
        if not request_id:
            return ToolResult.error("compose_workflow works only inside a request")
        workflows = [self._access.get_workflow(w) for w in self._workflow_ids()]
        workflows = [w for w in workflows if w is not None]
        agent_ids = self._agent_ids()
        now = time.time()
        try:
            plan = composed_plan(args, code_step_refs(workflows), now=now)
            check_plan(plan, _Registry(self._access), has_agent=agent_ids.__contains__, now=now)
        except ComposeError as exc:
            return ToolResult.error(str(exc))
        definition = plan["definition"]
        missing = missing_fields(definition.get("input_schema"), plan["input"])
        if missing:
            return ToolResult.error(
                "the input has no value for: " + ", ".join(missing)
                + ". Take it from the message or the board, or ask the user."
            )
        dedup_key = _dedup_key(request_id, args)
        schedule = plan["schedule"]
        try:
            if schedule is None:
                run = await self._relay.post_composed_run(
                    definition,
                    parent_request_id=request_id,
                    workflow_input=plan["input"],
                    max_attempts=plan["max_attempts"],
                    dedup_key=dedup_key,
                )
                return ToolResult.success(_dump({"run": run, "definition": definition}))
            started = await self._relay.post_composed_schedule(
                definition,
                parent_request_id=request_id,
                workflow_input=plan["input"],
                cron=schedule["cron"],
                until=schedule["until"],
                run_now=schedule["run_now"],
                max_attempts=plan["max_attempts"],
                dedup_key=dedup_key,
            )
            return ToolResult.success(_dump({"schedule": started, "definition": definition}))
        except WorkflowInputError as exc:
            return ToolResult.error(_input_errors(exc))
        except WorkflowDefinitionRefusedError as exc:
            return ToolResult.error(f"the host refused the workflow: {exc}")
        except Exception as exc:  # noqa: BLE001 - the relay's refusal is the answer
            return ToolResult.error(str(exc))


class _Registry:
    """The registry view ``validate_definition`` reads, over the host access."""

    def __init__(self, access: Any) -> None:
        self._access = access

    def get(self, workflow_id: str) -> Any:
        workflow = self._access.get_workflow(workflow_id)
        if workflow is None:
            raise KeyError(f"workflow '{workflow_id}' is not registered")
        return workflow


def workflow_manager_tools(relay: Any, access: Any) -> list[_WorkflowTool]:
    """The manager's tools over the relay and the host access of its process."""
    return [ManageWorkflowTool(relay, access), ComposeWorkflowTool(relay, access)]


__all__ = [
    "COMPOSE_WORKFLOW",
    "ComposeWorkflowTool",
    "MANAGE_WORKFLOW",
    "ManageWorkflowTool",
    "schedule_changes",
    "workflow_manager_tools",
]
