"""What the companion asks its model, and the text it answers with itself.

The classifier is one structured output call whose only field is an enum: the
host's agent ids, its workflow ids, ``compose``, ``runs``, ``schedule``,
``about`` and ``unclear``. A route to a workflow makes a second call whose
schema is the workflow's input schema. ``compose`` makes a second call that
writes a workflow from the host's agents and code steps. ``schedule`` makes a
second call that picks one of the conversation's open schedules and how to
change it. ``about`` and ``runs`` are answered with no model call.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Iterable, Optional

from mash.runtime.host.directory import AgentMetadata
from mash.runtime.structured_output import normalize_structured_output_schema

ABOUT = "about"
UNCLEAR = "unclear"
COMPOSE = "compose"
RUNS = "runs"
SCHEDULE = "schedule"

CLASSIFIER_PROMPT = """You route each user message in a conversation to the one agent or workflow
that handles it. You get the host's agents and workflows with their
descriptions, the conversation's board (every earlier entry, numbered, with
the agent that wrote it) and the new message.

Answer with one route:
- an agent id: the agent whose description fits the message. A follow-up on
  an earlier entry, such as a question about its answer or a change to it,
  goes to the agent that wrote that entry.
- a workflow id: the message asks for exactly what the workflow does.
- compose: the message asks for work to repeat on a schedule or watch for
  over time ("monitor", "notify me when", "check every hour", "every morning
  at 7"), or for a multi-step job the agents can do together, that no single
  agent or workflow does alone.
- runs: the message asks about the workflow runs or schedules this
  conversation started: their status, progress, next run or results so far.
- schedule: the message asks to change, pause, resume or cancel a workflow
  schedule this conversation set up: its times, how long it lasts, its input
  or its attempts.
- about: the message asks what you, the agents or the workflows can do.
- unclear: no agent or workflow fits, or more than one fits equally well.
"""

WORKFLOW_INPUT_PROMPT = """You fill in the input of a workflow from a user's message and the
conversation's board before it. Use only values the user gave or the board
states. Leave a field null when neither gives it; do not guess.
"""


def route_choices(agent_ids: Iterable[str], workflow_ids: Iterable[str]) -> list[str]:
    """The enum: agent ids, workflow ids, ``compose``, ``runs``, ``schedule``, ``about``
    and ``unclear``."""
    return list(
        dict.fromkeys([*agent_ids, *workflow_ids, COMPOSE, RUNS, SCHEDULE, ABOUT, UNCLEAR])
    )


def classifier_schema(choices: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {"route": {"type": "string", "enum": list(choices)}},
        "required": ["route"],
        "additionalProperties": False,
    }


def _agent_lines(agents: list[tuple[str, Optional[AgentMetadata]]]) -> list[str]:
    lines: list[str] = []
    for agent_id, meta in agents:
        if meta is None:
            lines.append(f"- {agent_id}")
            continue
        lines.append(f"- {agent_id} | {meta.display_name}: {meta.description}")
        if meta.capabilities:
            lines.append(f"  Capabilities: {', '.join(meta.capabilities)}")
        if meta.usage_guidance:
            lines.append(f"  Guidance: {meta.usage_guidance}")
    return lines


def _workflow_name(workflow: Any) -> tuple[str, str]:
    metadata = workflow.metadata if isinstance(getattr(workflow, "metadata", None), dict) else {}
    name = str(metadata.get("display_name") or workflow.workflow_id).strip()
    return name, str(metadata.get("description") or "").strip()


def _workflow_lines(workflows: list[Any]) -> list[str]:
    lines: list[str] = []
    for workflow in workflows:
        name, description = _workflow_name(workflow)
        head = f"- {workflow.workflow_id} | {name}"
        lines.append(f"{head}: {description}" if description else head)
    return lines


def classifier_input(
    *,
    agents: list[tuple[str, Optional[AgentMetadata]]],
    workflows: list[Any],
    board: str,
    message: str,
) -> str:
    sections = ["AGENTS", *_agent_lines(agents)]
    if workflows:
        sections += ["", "WORKFLOWS", *_workflow_lines(workflows)]
    sections += ["", "BOARD", board or "(no entries yet)", "", "MESSAGE", message]
    return "\n".join(sections)


def about_text(agents: list[tuple[str, Optional[AgentMetadata]]], workflows: list[Any]) -> str:
    """What the host can do, from its agents' and workflows' descriptions."""
    lines = ["I pass each message to the agent or workflow that fits it.", "", "Agents:"]
    for agent_id, meta in agents:
        if meta is None:
            lines.append(f"- {agent_id}")
        else:
            lines.append(f"- {meta.display_name} ({agent_id}): {meta.description}")
    if workflows:
        lines += ["", "Workflows:"]
        for workflow in workflows:
            name, description = _workflow_name(workflow)
            lines.append(
                f"- {name} ({workflow.workflow_id})" + (f": {description}" if description else "")
            )
    return "\n".join(lines)


def unclear_prompt() -> str:
    return "I'm not sure which agent should handle this. Pick one:"


# --- workflow input -----------------------------------------------------------


def _input_schema(workflow: Any) -> dict[str, Any]:
    model = getattr(workflow, "input_model", None)
    return model.model_json_schema() if model is not None else {}


def workflow_input_schema(workflow: Any) -> Optional[dict[str, Any]]:
    """The input call's schema: the workflow's own, with every field nullable.

    A field the model cannot fill comes back null, so the companion can ask
    the user for it. None when the workflow takes no input.
    """
    schema = _input_schema(workflow)
    properties = schema.get("properties") or {}
    if not properties:
        return None
    nullable = {
        name: {
            "anyOf": [{k: v for k, v in prop.items() if k != "description"}, {"type": "null"}],
            **({"description": prop["description"]} if "description" in prop else {}),
        }
        for name, prop in properties.items()
    }
    wrapped = {"type": "object", "properties": nullable}
    if "$defs" in schema:
        wrapped["$defs"] = schema["$defs"]
    return normalize_structured_output_schema(wrapped)


def workflow_input_message(workflow: Any, board: str, message: str) -> str:
    name, description = _workflow_name(workflow)
    head = f"WORKFLOW\n{workflow.workflow_id} | {name}" + (f": {description}" if description else "")
    return "\n".join([head, "", "BOARD", board or "(no entries yet)", "", "MESSAGE", message])


def missing_fields(workflow: Any, values: dict[str, Any]) -> list[tuple[str, str]]:
    """The required fields with no value: each name and its description."""
    schema = _input_schema(workflow)
    properties = schema.get("properties") or {}
    return [
        (name, str((properties.get(name) or {}).get("description") or name))
        for name in schema.get("required") or []
        if values.get(name) is None
    ]


def field_question(workflow: Any, name: str, description: str) -> str:
    title, _ = _workflow_name(workflow)
    if description and description != name:
        return f"To run {title} I need {name}: {description}"
    return f"To run {title} I need {name}."


def coerce_answer(workflow: Any, name: str, answer: str) -> Any:
    """The user's answer to a field question, as the field's JSON type."""
    prop = (_input_schema(workflow).get("properties") or {}).get(name) or {}
    return _coerce(prop.get("type"), answer)


# --- started runs ---------------------------------------------------------------


def started_reply(name: str, workflow_id: str, run: dict[str, Any], workflow_input: dict[str, Any]) -> str:
    """A run the companion started, as the user sees it and its board entry records it."""
    return "\n\n".join(
        [
            f"Started {name} ({workflow_id}) as run {run.get('run_id')}.",
            f"Input: {json.dumps(workflow_input, ensure_ascii=False, default=str)}",
            "Its result will come back to this conversation when it ends.",
        ]
    )


def scheduled_reply(name: str, schedule: dict[str, Any], workflow_input: dict[str, Any]) -> str:
    """A schedule the companion set up, as the user sees it and its board entry records it."""
    timing = f"It runs at cron `{schedule.get('cron')}` (UTC)"
    if schedule.get("until"):
        timing += f" until {_when(schedule.get('until'))}"
    timing += "."
    if schedule.get("next_fire_at"):
        timing += f" Next run {_when(schedule.get('next_fire_at'))}."
    elif schedule.get("fires"):
        timing += " The first run has started."
    return "\n\n".join(
        [
            f"Scheduled {name} ({schedule.get('workflow_id')}) as {schedule.get('schedule_id')}.",
            f"Input: {json.dumps(workflow_input, ensure_ascii=False, default=str)}",
            timing,
            (
                "A run reports here when it has something to tell you or fails, and the "
                "schedule reports when it ends. Ask me to change, pause, resume or cancel it."
            ),
        ]
    )


def refused_reply(name: str, workflow_id: str, error: Any) -> str:
    if not isinstance(error, str):
        error = json.dumps(error, ensure_ascii=False, default=str)
    return f"I could not start {name} ({workflow_id}): {error}"


def runs_text(runs: list[dict[str, Any]], schedules: list[dict[str, Any]] | None = None) -> str:
    """This conversation's schedules and runs, newest first, with no model call."""
    schedules = schedules or []
    if not runs and not schedules:
        return "This conversation hasn't started any workflow runs or schedules."
    lines: list[str] = []
    if schedules:
        lines.append("Workflow schedules in this conversation, newest first:")
        for schedule in schedules:
            status = str(schedule.get("status") or "")
            head = (
                f"- {schedule.get('workflow_id')} ({schedule.get('schedule_id')}): {status}, "
                f"cron `{schedule.get('cron')}` UTC"
            )
            if schedule.get("end_reason"):
                head += f", ended: {schedule.get('end_reason')}"
            if schedule.get("until"):
                head += f", until {_when(schedule.get('until'))}"
            if status == "active" and schedule.get("next_fire_at"):
                head += f", next run {_when(schedule.get('next_fire_at'))}"
            head += f", {int(schedule.get('fires') or 0)} run(s)"
            if schedule.get("failures"):
                head += f", {int(schedule.get('failures'))} failed in a row"
            lines.append(head)
            if schedule.get("last_output") is not None:
                lines.append(
                    "  Last output: "
                    + json.dumps(schedule.get("last_output"), ensure_ascii=False, default=str)
                )
    if runs:
        if lines:
            lines.append("")
        lines.append("Workflow runs in this conversation, newest first:")
        for run in runs:
            head = f"- {run.get('workflow_id')} ({run.get('run_id')}): {run.get('status')}"
            if run.get("schedule_id"):
                head += f", from schedule {run.get('schedule_id')}"
            lines.append(head)
            if run.get("result") is not None:
                lines.append(
                    f"  Output: {json.dumps(run.get('result'), ensure_ascii=False, default=str)}"
                )
            if run.get("error"):
                lines.append(f"  Error: {run.get('error')}")
    return "\n".join(lines)


def _when(epoch: Any) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(float(epoch or 0)))


# --- schedule changes --------------------------------------------------------------

SCHEDULE_PROMPT = """You change one of the workflow schedules this conversation set up, as the
user's message asks. You get the conversation's open schedules, the board and
the message.

Pick the schedule the message means (schedule_id) and the action:
- pause: stop it firing until it is resumed.
- resume: fire it again from its next cron time.
- cancel: end it for good.
- edit: change only what the message asks for and leave the rest:
  - cron: the new 5-field cron expression (minute hour day-of-month month
    day-of-week) in UTC, or null to keep it. Write times in UTC: when the user
    gives a time zone or offset, convert to UTC; when they give a clock time
    with no zone, take it as UTC. Cron times are at least 5 minutes apart.
  - end: "keep" the end as it is, "set" it to until_in_seconds from now, or
    "remove" it so the schedule runs until cancelled. A schedule that runs more
    than once an hour needs an end at most 86400 seconds away.
  - input: the whole new input as JSON text, starting from the schedule's
    current input with the user's changes applied, or "" to keep it.
  - max_attempts: how many times a failing step is tried, 1 to 5, or null to
    keep it.
- none: the message doesn't say which schedule or what to change. Put the
  question to ask the user in reply.

Fill every field; the ones the action doesn't use are null, "keep" or "".
"""


def schedule_schema(schedule_ids: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "schedule_id": {"type": "string", "enum": [*schedule_ids, ""]},
            "action": {"type": "string", "enum": ["edit", "pause", "resume", "cancel", "none"]},
            "cron": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "end": {"type": "string", "enum": ["keep", "set", "remove"]},
            "until_in_seconds": {"anyOf": [{"type": "number"}, {"type": "null"}]},
            "input": {"type": "string"},
            "max_attempts": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
            "reply": {"type": "string"},
        },
        "required": [
            "schedule_id", "action", "cron", "end", "until_in_seconds", "input",
            "max_attempts", "reply",
        ],
        "additionalProperties": False,
    }


def schedule_input(*, schedules: list[dict[str, Any]], board: str, message: str) -> str:
    lines = ["OPEN SCHEDULES"]
    for schedule in schedules:
        line = (
            f"- {schedule.get('schedule_id')}: workflow {schedule.get('workflow_id')}, "
            f"{schedule.get('status')}, cron `{schedule.get('cron')}` UTC, "
            + (f"until {_when(schedule['until'])}" if schedule.get("until") else "no end")
        )
        if schedule.get("next_fire_at"):
            line += f", next run {_when(schedule['next_fire_at'])}"
        line += (
            f", max_attempts {schedule.get('max_attempts') or 1}, input "
            + json.dumps(schedule.get("workflow_input") or {}, ensure_ascii=False, default=str)
        )
        lines.append(line)
    return "\n".join(
        [*lines, "", "BOARD", board or "(no entries yet)", "", "MESSAGE", message]
    )


def schedule_edit_args(output: dict[str, Any]) -> dict[str, Any] | str:
    """The schedule call's edit as ``change_workflow_schedule`` arguments, or the error."""
    args: dict[str, Any] = {}
    if output.get("cron"):
        args["cron"] = str(output["cron"])
    end = output.get("end")
    if end == "remove":
        args["no_end"] = True
    elif end == "set":
        if output.get("until_in_seconds") is None:
            return "the new end has no until_in_seconds"
        args["until_in_seconds"] = output["until_in_seconds"]
    raw = str(output.get("input") or "").strip()
    if raw:
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            return f"the new input is not valid JSON: {exc.msg}"
        if not isinstance(value, dict):
            return "the new input must be a JSON object"
        args["input"] = value
    if output.get("max_attempts") is not None:
        args["max_attempts"] = output["max_attempts"]
    return args


def schedule_changed_reply(action: str, schedule: dict[str, Any]) -> str:
    """What the companion says after changing a schedule; its board entry too."""
    head = f"{schedule.get('workflow_id')} ({schedule.get('schedule_id')})"
    if action == "pause":
        return f"Paused {head}. It runs again when you ask me to resume it."
    if action == "cancel":
        return f"Cancelled {head}. It won't run again."
    if schedule.get("status") == "ended":
        return f"{head} has ended ({schedule.get('end_reason')}): its end had passed."
    timing = f"It runs at cron `{schedule.get('cron')}` (UTC)"
    timing += f" until {_when(schedule['until'])}." if schedule.get("until") else " with no end."
    if schedule.get("status") == "paused":
        timing += " It is paused."
    elif schedule.get("next_fire_at"):
        timing += f" Next run {_when(schedule['next_fire_at'])}."
    lines = [f"{'Resumed' if action == 'resume' else 'Changed'} {head}.", timing]
    if action == "edit":
        lines.append(
            "Input: "
            + json.dumps(schedule.get("workflow_input") or {}, ensure_ascii=False, default=str)
        )
    return "\n\n".join(lines)


# --- compose ---------------------------------------------------------------------

COMPOSE_PROMPT = """You write a workflow for the user's message from the host's agents and code
steps. A workflow is an ordered list of steps; each step's output feeds the
next step's input, merged over the workflow input. The last step's output is
the run's result.

Step kinds:
- agent: one run of a host agent. Give agent_id, an instruction saying what the
  step must find or produce, and output_schema. Agent steps run unattended:
  they observe and report. They never buy, send, book or change anything, and
  can't ask the user anything; that happens after the run, in the conversation.
- sandbox: a short Python 3 program (standard library only) that reads the
  step input as one JSON object on stdin and prints one JSON object on stdout.
  Use it for deterministic checks: comparing a number, picking the lowest
  price. Give code and output_schema.
- code: one of the host's registered code steps, named in code_ref.

Schemas (input_schema, output_schema, and the workflow's input_schema) are JSON
Schema objects written as JSON text, with "type": "object" and "properties".
An empty input_schema passes the whole input through.

Schedule: for work to repeat or watch for, set cron to a 5-field cron
expression (minute hour day-of-month month day-of-week) in UTC. Each run starts
from the previous run's last output. Write times in UTC: when the user gives a
time zone or offset, convert to UTC; when they give a clock time with no zone,
take it as UTC. Cron times are at least 5 minutes apart. A schedule that runs
more than once an hour is a watch: set until_in_seconds, at most 86400. A
schedule that runs hourly or less often may leave until_in_seconds null to run
until it is cancelled. Set run_now true to start the first run at once instead
of at the first cron time (usual for a watch). The last step's output_schema
must have a boolean "done" property, a boolean "notify" property, or both:
"done": true ends the schedule (a watch that found what it looked for);
"notify": true tells the user about this run (a recurring report notifies
every time; a check notifies only when something needs the user). For a
one-time job leave cron and until_in_seconds null; the run goes once.

Workflow input: put what the user gave in input_schema and input (JSON text of
an object). Leave a value null when the user didn't give it; don't guess.
max_attempts is how many times a failing step is tried, 1 to 5.
name is a short lowercase slug for the workflow, such as "tv-price-watch".
"""

COMPOSE_MAX_STEPS = 6
_SLUG = re.compile(r"[^a-z0-9-]+")


def code_step_refs(workflows: list[Any]) -> dict[str, Any]:
    """The registered code steps a composed workflow may use, by ``workflow_id/step_id``."""
    from mash.workflows.spec import CodeStep

    refs: dict[str, Any] = {}
    for workflow in workflows:
        for step in workflow.steps:
            if isinstance(step, CodeStep):
                refs[f"{workflow.workflow_id}/{step.step_id}"] = step
    return refs


def compose_schema(agent_ids: list[str], refs: list[str]) -> dict[str, Any]:
    nullable_number = {"anyOf": [{"type": "number"}, {"type": "null"}]}
    step = {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["agent", "sandbox", "code"]},
            "step_id": {"type": "string"},
            "agent_id": {"type": "string", "enum": [*agent_ids, ""]},
            "code_ref": {"type": "string", "enum": [*refs, ""]},
            "instruction": {"type": "string"},
            "code": {"type": "string"},
            "input_schema": {"type": "string"},
            "output_schema": {"type": "string"},
        },
        "required": [
            "kind", "step_id", "agent_id", "code_ref", "instruction", "code",
            "input_schema", "output_schema",
        ],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "steps": {"type": "array", "items": step},
            "input_schema": {"type": "string"},
            "input": {"type": "string"},
            "cron": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "until_in_seconds": nullable_number,
            "run_now": {"type": "boolean"},
            "max_attempts": {"type": "integer"},
        },
        "required": [
            "name", "steps", "input_schema", "input", "cron",
            "until_in_seconds", "run_now", "max_attempts",
        ],
        "additionalProperties": False,
    }


def compose_input(
    *,
    agents: list[tuple[str, Optional[AgentMetadata]]],
    refs: dict[str, Any],
    board: str,
    message: str,
    error: str | None = None,
) -> str:
    sections = ["AGENTS", *_agent_lines(agents)]
    if refs:
        sections += ["", "CODE STEPS"]
        for ref, step in refs.items():
            sections.append(
                f"- {ref}: input {json.dumps(step.input.model_json_schema())} "
                f"output {json.dumps(step.output.model_json_schema())}"
            )
    sections += ["", "BOARD", board or "(no entries yet)", "", "MESSAGE", message]
    if error:
        sections += ["", "YOUR LAST WORKFLOW WAS REFUSED", error, "Fix it."]
    return "\n".join(sections)


class ComposeError(ValueError):
    """The compose call's output isn't a workflow that can run."""


def composed_plan(output: dict[str, Any], refs: dict[str, Any], *, now: float) -> dict[str, Any]:
    """The compose call's output as a definition, input, schedule and attempts.

    ``schedule`` is ``{"cron", "until", "run_now"}`` for a scheduled workflow
    and None for a run that goes once.

    Raises :class:`ComposeError` for output that can't be read as a workflow.
    """
    steps_out = list(output.get("steps") or [])
    if not steps_out:
        raise ComposeError("the workflow has no steps")
    if len(steps_out) > COMPOSE_MAX_STEPS:
        raise ComposeError(f"the workflow has more than {COMPOSE_MAX_STEPS} steps")
    steps: list[dict[str, Any]] = []
    for index, raw in enumerate(steps_out):
        kind = raw.get("kind")
        step_id = str(raw.get("step_id") or f"step-{index + 1}").strip()
        input_schema = _schema_text(raw.get("input_schema"), f"step '{step_id}' input_schema")
        output_schema = _schema_text(raw.get("output_schema"), f"step '{step_id}' output_schema")
        if kind == "code":
            ref = str(raw.get("code_ref") or "")
            if ref not in refs:
                raise ComposeError(f"step '{step_id}' names no registered code step")
            workflow_id, ref_step = ref.split("/", 1)
            steps.append({"kind": "code", "step_id": ref_step, "workflow_id": workflow_id})
        elif kind == "agent":
            if output_schema is None:
                raise ComposeError(f"step '{step_id}' needs an output_schema")
            steps.append(
                {
                    "kind": "agent",
                    "step_id": step_id,
                    "agent_id": str(raw.get("agent_id") or ""),
                    "instruction": str(raw.get("instruction") or "").strip() or None,
                    "input_schema": input_schema,
                    "output_schema": output_schema,
                }
            )
        elif kind == "sandbox":
            if output_schema is None:
                raise ComposeError(f"step '{step_id}' needs an output_schema")
            steps.append(
                {
                    "kind": "sandbox",
                    "step_id": step_id,
                    "code": str(raw.get("code") or ""),
                    "input_schema": input_schema,
                    "output_schema": output_schema,
                }
            )
        else:
            raise ComposeError(f"step '{step_id}' has an unknown kind")
    slug = _SLUG.sub("-", str(output.get("name") or "").lower()).strip("-")[:55]
    definition = {
        "workflow_id": f"composed-{slug}" if slug else "composed",
        "input_schema": _schema_text(output.get("input_schema"), "input_schema"),
        "steps": steps,
    }
    try:
        values = json.loads(str(output.get("input") or "{}"))
    except json.JSONDecodeError as exc:
        raise ComposeError(f"input is not JSON: {exc.msg}") from exc
    if not isinstance(values, dict):
        raise ComposeError("input must be a JSON object")
    cron = str(output.get("cron") or "").strip()
    schedule = None
    if cron:
        until_in = output.get("until_in_seconds")
        schedule = {
            "cron": cron,
            "until": now + float(until_in) if until_in else None,
            "run_now": bool(output.get("run_now")),
        }
    attempts = output.get("max_attempts")
    max_attempts = min(5, max(1, int(attempts))) if isinstance(attempts, int) else 1
    return {
        "definition": definition,
        "input": values,
        "schedule": schedule,
        "max_attempts": max_attempts,
    }


def _schema_text(text: Any, label: str) -> Optional[dict[str, Any]]:
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        schema = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ComposeError(f"{label} is not JSON: {exc.msg}") from exc
    if not isinstance(schema, dict):
        raise ComposeError(f"{label} must be a JSON object")
    return schema


def schema_missing_fields(schema: Optional[dict[str, Any]], values: dict[str, Any]) -> list[tuple[str, str]]:
    """A composed input schema's required fields with no value: name and description."""
    properties = (schema or {}).get("properties") or {}
    return [
        (name, str((properties.get(name) or {}).get("description") or name))
        for name in (schema or {}).get("required") or []
        if values.get(name) is None
    ]


def coerce_schema_answer(schema: Optional[dict[str, Any]], name: str, answer: str) -> Any:
    """The user's answer to a composed workflow's field question, as its JSON type."""
    prop = ((schema or {}).get("properties") or {}).get(name) or {}
    return _coerce(prop.get("type"), answer)


def _coerce(kind: Any, answer: str) -> Any:
    text = answer.strip()
    if kind in ("integer", "number", "boolean", "array", "object"):
        try:
            return json.loads(text.lower() if kind == "boolean" else text)
        except ValueError:
            return text
    return text


# --- run reports --------------------------------------------------------------

REPORT_PROMPT = """A workflow run this conversation started has ended, or a workflow schedule it
set up has ended. Tell the user what it found. You get the conversation's
board, where the start and the user's request usually are, and the run as it
ended: its workflow, input, status, error and output; for a scheduled run,
also its schedule: cron (UTC), status, next run and why it ended.

Write the report to the user, in a few sentences: the result that answers
what they asked for. When the run failed or was cancelled, say so and why.
When the schedule ended or paused, say so and why, and what its last run
found, if anything. When the schedule goes on, you may say when it runs next.
Use only what the run, the schedule and the board say; don't guess beyond
them.
"""

# The most characters of the run's output a report call reads.
REPORT_OUTPUT_CHARS = 8000


def schedule_id_of(exit_event: dict[str, Any]) -> str | None:
    """The schedule a workflow event is about, if any."""
    schedule = exit_event.get("schedule")
    return schedule.get("schedule_id") if isinstance(schedule, dict) else None


def report_schema() -> dict[str, Any]:
    """The report call's schema: the text the user reads."""
    return {
        "type": "object",
        "properties": {"report": {"type": "string"}},
        "required": ["report"],
        "additionalProperties": False,
    }


def report_input(*, name: str, exit_event: dict[str, Any], board: str) -> str:
    """The report call's input: the board and the run as its exit event left it."""
    output = json.dumps(exit_event.get("output") or {}, ensure_ascii=False, sort_keys=True)
    if len(output) > REPORT_OUTPUT_CHARS:
        output = output[: REPORT_OUTPUT_CHARS - 1] + "…"
    lines = [f"Workflow: {name} ({exit_event.get('workflow_id')})"]
    schedule = exit_event.get("schedule")
    if isinstance(schedule, dict):
        line = (
            f"Schedule: {schedule.get('schedule_id')}, cron `{schedule.get('cron')}` UTC, "
            f"status {schedule.get('status')}"
        )
        if schedule.get("end_reason"):
            line += f", ended: {schedule.get('end_reason')}"
        if schedule.get("status") == "paused":
            line += f" after {int(schedule.get('failures') or 0)} failed runs in a row"
        if schedule.get("next_fire_at"):
            line += f", next run {_when(schedule.get('next_fire_at'))}"
        if schedule.get("until"):
            line += f", until {_when(schedule.get('until'))}"
        lines.append(line)
    else:
        lines.append("Schedule: none, the run went once")
    if exit_event.get("run_id"):
        lines += [
            f"Run: {exit_event.get('run_id')}",
            f"Input: {json.dumps(exit_event.get('input') or {}, ensure_ascii=False, sort_keys=True)}",
            f"Status: {exit_event.get('status')}",
        ]
    else:
        lines.append("Run: none")
    if exit_event.get("error"):
        lines.append(f"Error: {exit_event['error']}")
    if exit_event.get("run_id"):
        lines.append(f"Output: {output}")
    return "\n".join(["BOARD", board or "(no entries yet)", "", "RUN", *lines])


__all__ = [
    "ABOUT",
    "CLASSIFIER_PROMPT",
    "COMPOSE",
    "COMPOSE_PROMPT",
    "ComposeError",
    "REPORT_PROMPT",
    "RUNS",
    "SCHEDULE",
    "SCHEDULE_PROMPT",
    "UNCLEAR",
    "code_step_refs",
    "coerce_schema_answer",
    "compose_input",
    "compose_schema",
    "composed_plan",
    "refused_reply",
    "report_input",
    "report_schema",
    "runs_text",
    "schedule_changed_reply",
    "schedule_edit_args",
    "schedule_id_of",
    "schedule_input",
    "schedule_schema",
    "scheduled_reply",
    "schema_missing_fields",
    "started_reply",
    "WORKFLOW_INPUT_PROMPT",
    "about_text",
    "classifier_input",
    "classifier_schema",
    "coerce_answer",
    "field_question",
    "missing_fields",
    "route_choices",
    "unclear_prompt",
    "workflow_input_message",
    "workflow_input_schema",
]
