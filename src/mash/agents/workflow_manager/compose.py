"""A composed workflow, from ``compose_workflow``'s arguments to a checked plan.

The manager writes a workflow as tool arguments: a name, steps, an input
schema and input, and an optional schedule. ``composed_plan`` turns them into
a definition the host can run, and ``check_plan`` checks it against the
host's agents, code steps and schedule bounds before it starts. Either raises
:class:`ComposeError` with the reason, which goes back to the manager as the
tool's error.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Optional

COMPOSE_MAX_STEPS = 6
_SLUG = re.compile(r"[^a-z0-9-]+")


class ComposeError(ValueError):
    """The arguments aren't a workflow that can run."""


def code_step_refs(workflows: list[Any]) -> dict[str, Any]:
    """The registered code steps a composed workflow may use, by ``workflow_id/step_id``."""
    from mash.workflows.spec import CodeStep

    refs: dict[str, Any] = {}
    for workflow in workflows:
        for step in workflow.steps:
            if isinstance(step, CodeStep):
                refs[f"{workflow.workflow_id}/{step.step_id}"] = step
    return refs


def _schema(value: Any, label: str) -> Optional[dict[str, Any]]:
    """A JSON Schema argument: an object, JSON text of one, or nothing."""
    if value is None or value == "" or value == {}:
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ComposeError(f"{label} is not JSON: {exc.msg}") from exc
    if not isinstance(value, dict):
        raise ComposeError(f"{label} must be a JSON Schema object")
    return value


def composed_plan(args: dict[str, Any], refs: dict[str, Any], *, now: float) -> dict[str, Any]:
    """The arguments as a definition, input, schedule and attempts.

    ``schedule`` is ``{"cron", "until", "run_now"}`` for a scheduled workflow
    and None for a run that goes once.
    """
    raw_steps = args.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ComposeError("the workflow has no steps")
    if len(raw_steps) > COMPOSE_MAX_STEPS:
        raise ComposeError(f"the workflow has more than {COMPOSE_MAX_STEPS} steps")
    steps: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_steps):
        if not isinstance(raw, dict):
            raise ComposeError(f"step {index + 1} must be an object")
        kind = raw.get("kind")
        step_id = str(raw.get("step_id") or f"step-{index + 1}").strip()
        input_schema = _schema(raw.get("input_schema"), f"step '{step_id}' input_schema")
        output_schema = _schema(raw.get("output_schema"), f"step '{step_id}' output_schema")
        if kind == "code":
            ref = str(raw.get("code_ref") or "")
            if ref not in refs:
                raise ComposeError(f"step '{step_id}' names no registered code step")
            workflow_id, ref_step = ref.split("/", 1)
            steps.append({"kind": "code", "step_id": ref_step, "workflow_id": workflow_id})
        elif kind in ("agent", "sandbox"):
            if output_schema is None:
                raise ComposeError(f"step '{step_id}' needs an output_schema")
            step: dict[str, Any] = {
                "kind": kind,
                "step_id": step_id,
                "input_schema": input_schema,
                "output_schema": output_schema,
            }
            if kind == "agent":
                step["agent_id"] = str(raw.get("agent_id") or "")
                step["instruction"] = str(raw.get("instruction") or "").strip() or None
            else:
                step["code"] = str(raw.get("code") or "")
            steps.append(step)
        else:
            raise ComposeError(f"step '{step_id}' has an unknown kind")
    slug = _SLUG.sub("-", str(args.get("name") or "").lower()).strip("-")[:55]
    definition = {
        "workflow_id": f"composed-{slug}" if slug else "composed",
        "input_schema": _schema(args.get("input_schema"), "input_schema"),
        "steps": steps,
    }
    values = args.get("input")
    if values is None:
        values = {}
    if not isinstance(values, dict):
        raise ComposeError("input must be an object")
    cron = str(args.get("cron") or "").strip()
    schedule = None
    if cron:
        until_in = args.get("until_in_seconds")
        schedule = {
            "cron": cron,
            "until": now + float(until_in) if until_in else None,
            "run_now": bool(args.get("run_now")),
        }
    attempts = args.get("max_attempts")
    max_attempts = min(5, max(1, int(attempts))) if isinstance(attempts, int) else 1
    return {
        "definition": definition,
        "input": dict(values),
        "schedule": schedule,
        "max_attempts": max_attempts,
    }


def check_plan(
    plan: dict[str, Any],
    registry: Any,
    *,
    has_agent: Callable[[str], bool],
    now: float,
) -> None:
    """Check the plan's definition and schedule as the host will; raise :class:`ComposeError`."""
    from mash.workflows.definition import DefinitionError, WorkflowDefinition, validate_definition
    from mash.workflows.schedule import validate_schedule

    schedule = plan["schedule"]
    try:
        if schedule is not None:
            validate_schedule(schedule["cron"], schedule["until"], now=now)
        validate_definition(
            WorkflowDefinition.model_validate(plan["definition"]),
            registry,
            has_agent=has_agent,
            scheduled=schedule is not None,
        )
    except (DefinitionError, ValueError) as exc:
        raise ComposeError(str(exc)) from exc


def missing_fields(schema: Optional[dict[str, Any]], values: dict[str, Any]) -> list[str]:
    """The schema's required fields with no value, each with its description."""
    properties = (schema or {}).get("properties") or {}
    missing: list[str] = []
    for name in (schema or {}).get("required") or []:
        if values.get(name) is None:
            description = str((properties.get(name) or {}).get("description") or "").strip()
            missing.append(f"{name} ({description})" if description else name)
    return missing


__all__ = [
    "COMPOSE_MAX_STEPS",
    "ComposeError",
    "check_plan",
    "code_step_refs",
    "composed_plan",
    "missing_fields",
]
