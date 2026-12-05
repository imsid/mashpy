"""The workflow definition a run stores and executes.

A run carries its own definition, so every tick, resume and recovery runs the
same steps the run started with, never whatever the registry holds now. The
definition is JSON:

- an agent step is stored whole, as data: agent id, instruction, skill, input
  and output JSON schemas, timeout;
- a sandbox code step is stored whole, as data: code, input and output JSON
  schemas, timeout;
- a Python code step is stored as a reference, the registered workflow and
  step id that define it, and is looked up in the host's registry when the
  run executes. A run whose referenced code step is gone fails.

:func:`validate_definition` is the one check every definition passes before a
run starts, registered or composed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, Callable, Literal, Union

import jsonschema
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .spec import AgentStep, CodeStep, SandboxCodeStep, WorkflowSpec

if TYPE_CHECKING:
    from .registry import WorkflowRegistry


class CodeStepRef(BaseModel):
    """A registered Python code step: ``workflow_id`` defines step ``step_id``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["code"] = "code"
    step_id: str
    workflow_id: str


class AgentStepDefinition(BaseModel):
    """An agent step as data: one run of ``agent_id``'s loop."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["agent"] = "agent"
    step_id: str
    agent_id: str
    instruction: str | None = None
    skill_name: str | None = None
    # None passes the merged input through unchanged.
    input_schema: dict[str, Any] | None = None
    output_schema: dict[str, Any]
    timeout_s: float | None = Field(default=None, gt=0)


class SandboxStepDefinition(BaseModel):
    """A sandbox code step as data: Python run in the policy's sandbox."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["sandbox"] = "sandbox"
    step_id: str
    code: str = Field(min_length=1)
    # None passes the merged input through unchanged.
    input_schema: dict[str, Any] | None = None
    output_schema: dict[str, Any]
    timeout_s: float | None = Field(default=None, gt=0)


StepDefinition = Annotated[
    Union[CodeStepRef, AgentStepDefinition, SandboxStepDefinition],
    Field(discriminator="kind"),
]


class WorkflowDefinition(BaseModel):
    """The steps a run executes, stored on the run."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    workflow_id: str
    input_schema: dict[str, Any] | None = None
    steps: list[StepDefinition] = Field(min_length=1)

    @classmethod
    def from_spec(cls, spec: WorkflowSpec) -> "WorkflowDefinition":
        """Serialize a registered spec, with its code steps as references."""
        steps: list[CodeStepRef | AgentStepDefinition | SandboxStepDefinition] = []
        for step in spec.steps:
            if isinstance(step, CodeStep):
                steps.append(CodeStepRef(step_id=step.step_id, workflow_id=spec.workflow_id))
            elif isinstance(step, AgentStep):
                steps.append(
                    AgentStepDefinition(
                        step_id=step.step_id,
                        agent_id=step.agent_id,
                        instruction=step.instruction,
                        skill_name=step.skill_name,
                        input_schema=schema_for(step.input),
                        output_schema=schema_for(step.output) or {},
                        timeout_s=step.timeout_s,
                    )
                )
            elif isinstance(step, SandboxCodeStep):
                steps.append(
                    SandboxStepDefinition(
                        step_id=step.step_id,
                        code=step.code,
                        input_schema=step.input,
                        output_schema=step.output,
                        timeout_s=step.timeout_s,
                    )
                )
            else:
                raise TypeError(f"step '{step.step_id}' has an unknown kind")
        return cls(
            workflow_id=spec.workflow_id,
            input_schema=schema_for(spec.input_model),
            steps=steps,
        )


class DefinitionError(ValueError):
    """A workflow definition that can't be run."""


@dataclass(frozen=True)
class AgentRunStep:
    """An agent step ready to execute, built from its stored definition."""

    step_id: str
    agent_id: str
    instruction: str | None
    skill_name: str | None
    input_schema: dict[str, Any] | None
    output_schema: dict[str, Any]
    timeout_s: float | None
    kind: str = "agent"


@dataclass(frozen=True)
class SandboxRunStep:
    """A sandbox code step ready to execute, built from its stored definition."""

    step_id: str
    code: str
    input_schema: dict[str, Any] | None
    output_schema: dict[str, Any]
    timeout_s: float | None
    kind: str = "sandbox"


RunStep = Union[CodeStep, AgentRunStep, SandboxRunStep]


def load_definition(raw: dict[str, Any] | None) -> WorkflowDefinition:
    """The stored definition, or ``DefinitionError`` if the run has none."""
    try:
        return WorkflowDefinition.model_validate(raw or {})
    except ValidationError as exc:
        raise DefinitionError(f"the run has no valid stored definition: {exc}") from exc


def resolve_steps(
    definition: WorkflowDefinition, registry: "WorkflowRegistry"
) -> list[RunStep]:
    """The executable steps: code references looked up, data steps as stored."""
    steps: list[RunStep] = []
    for step in definition.steps:
        if isinstance(step, CodeStepRef):
            steps.append(_registered_code_step(step, registry))
        elif isinstance(step, AgentStepDefinition):
            steps.append(
                AgentRunStep(
                    step_id=step.step_id,
                    agent_id=step.agent_id,
                    instruction=step.instruction,
                    skill_name=step.skill_name,
                    input_schema=step.input_schema,
                    output_schema=step.output_schema,
                    timeout_s=step.timeout_s,
                )
            )
        else:
            steps.append(
                SandboxRunStep(
                    step_id=step.step_id,
                    code=step.code,
                    input_schema=step.input_schema,
                    output_schema=step.output_schema,
                    timeout_s=step.timeout_s,
                )
            )
    return steps


def validate_definition(
    definition: WorkflowDefinition,
    registry: "WorkflowRegistry",
    *,
    has_agent: Callable[[str], bool],
    scheduled: bool,
) -> list[RunStep]:
    """Check a definition can run, and return its executable steps.

    Every step id is unique, every agent id is on the host, every code
    reference resolves, every stored schema is a valid JSON schema, adjacent
    steps fit (each required input field comes from the workflow input or the
    previous step's output, when the workflow input schema is known), and a
    scheduled run's last step declares a ``done`` or ``notify`` output field. Raises
    :class:`DefinitionError` with the first problem.
    """
    seen: set[str] = set()
    for step in definition.steps:
        if step.step_id in seen:
            raise DefinitionError(f"step '{step.step_id}' is defined twice")
        seen.add(step.step_id)
        if isinstance(step, AgentStepDefinition) and not has_agent(step.agent_id):
            raise DefinitionError(
                f"step '{step.step_id}': agent '{step.agent_id}' is not on this host"
            )
        if isinstance(step, (AgentStepDefinition, SandboxStepDefinition)):
            for label, schema in (("input", step.input_schema), ("output", step.output_schema)):
                if schema is not None:
                    _check_schema(schema, f"step '{step.step_id}' {label} schema")
    if definition.input_schema is not None:
        _check_schema(definition.input_schema, "workflow input schema")

    steps = resolve_steps(definition, registry)
    base = _fields(definition.input_schema) if definition.input_schema is not None else None
    prev_output: set[str] | None = None
    for step in steps:
        required = input_required_fields(step)
        if base is not None and required is not None:
            available = base | (prev_output or set())
            missing = required - available
            if missing:
                raise DefinitionError(
                    f"step '{step.step_id}' needs input fields that neither the workflow "
                    f"input nor the previous step's output provides: {sorted(missing)}"
                )
        prev_output = output_fields(step)
    if scheduled and not {"done", "notify"} & output_fields(steps[-1]):
        raise DefinitionError(
            f"a scheduled workflow's last step must output 'done', 'notify' or both; "
            f"step '{steps[-1].step_id}' outputs neither"
        )
    return steps


def steps_use_identity(steps: list[RunStep]) -> bool:
    """Whether a run of these steps submits agent requests or uses the sandbox,
    and so needs an app and a policy."""
    return any(
        isinstance(step, (AgentRunStep, SandboxRunStep))
        or (isinstance(step, CodeStep) and step.agent_ids)
        for step in steps
    )


def schema_errors(value: dict[str, Any], schema: dict[str, Any]) -> list[dict[str, Any]]:
    """Where ``value`` breaks ``schema``, shaped like pydantic's errors."""
    validator = jsonschema.Draft202012Validator(schema)
    return [
        {"loc": list(error.absolute_path), "msg": error.message, "type": error.validator}
        for error in sorted(validator.iter_errors(value), key=lambda e: list(e.absolute_path))
    ]


def output_fields(step: RunStep) -> set[str]:
    """The top-level fields a step's output declares."""
    if isinstance(step, CodeStep):
        return set(step.output.model_fields)
    return _fields(step.output_schema)


def input_required_fields(step: RunStep) -> set[str] | None:
    """The required top-level input fields, or None for a passthrough input."""
    if isinstance(step, CodeStep):
        return {
            name for name, field in step.input.model_fields.items() if field.is_required()
        }
    if step.input_schema is None:
        return None
    required = step.input_schema.get("required")
    return {str(name) for name in required} if isinstance(required, list) else set()


def _fields(schema: dict[str, Any]) -> set[str]:
    properties = schema.get("properties")
    return set(properties) if isinstance(properties, dict) else set()


def _check_schema(schema: dict[str, Any], label: str) -> None:
    try:
        jsonschema.Draft202012Validator.check_schema(schema)
    except jsonschema.SchemaError as exc:
        raise DefinitionError(f"{label} is not a valid JSON schema: {exc.message}") from exc


def _registered_code_step(ref: CodeStepRef, registry: "WorkflowRegistry") -> CodeStep:
    try:
        workflow = registry.get(ref.workflow_id)
    except KeyError as exc:
        raise DefinitionError(
            f"code step '{ref.step_id}': workflow '{ref.workflow_id}' is no longer registered"
        ) from exc
    for step in workflow.steps:
        if isinstance(step, CodeStep) and step.step_id == ref.step_id:
            return step
    raise DefinitionError(
        f"code step '{ref.step_id}' is no longer registered in workflow '{ref.workflow_id}'"
    )


def coerce_to_schema(
    value: dict[str, Any], schema: dict[str, Any], *, label: str
) -> dict[str, Any]:
    """Fill top-level defaults, drop undeclared fields, and validate.

    Mirrors what a pydantic model does at a step boundary, for a schema
    stored as data. An open schema (no ``properties``, or
    ``additionalProperties`` allowed) keeps every field.
    """
    properties = schema.get("properties")
    coerced = dict(value)
    if isinstance(properties, dict):
        for name, prop in properties.items():
            if name not in coerced and isinstance(prop, dict) and "default" in prop:
                coerced[name] = prop["default"]
        if not schema.get("additionalProperties", False):
            coerced = {name: item for name, item in coerced.items() if name in properties}
    try:
        jsonschema.validate(coerced, schema)
    except jsonschema.ValidationError as exc:
        raise ValueError(f"{label} does not match its schema: {exc.message}") from exc
    return coerced


def schema_for(value: Any) -> dict[str, Any] | None:
    """A pydantic model's JSON schema, a schema dict as is, or None."""
    if value is None:
        return None
    if isinstance(value, dict):
        return dict(value)
    return dict(value.model_json_schema())


__all__ = [
    "AgentRunStep",
    "AgentStepDefinition",
    "CodeStepRef",
    "DefinitionError",
    "RunStep",
    "SandboxRunStep",
    "SandboxStepDefinition",
    "StepDefinition",
    "WorkflowDefinition",
    "coerce_to_schema",
    "input_required_fields",
    "load_definition",
    "output_fields",
    "schema_errors",
    "steps_use_identity",
    "resolve_steps",
    "schema_for",
    "validate_definition",
]
