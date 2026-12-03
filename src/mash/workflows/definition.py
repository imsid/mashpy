"""The workflow definition a run stores and executes.

A run carries its own definition, so every tick, resume and recovery runs the
same steps the run started with, never whatever the registry holds now. The
definition is JSON:

- an agent step is stored whole, as data: agent id, skill, input and output
  JSON schemas, timeout;
- a Python code step is stored as a reference, the registered workflow and
  step id that define it, and is looked up in the host's registry when the
  run executes. A run whose referenced code step is gone fails.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, Literal, Union

import jsonschema
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .spec import AgentStep, CodeStep, WorkflowSpec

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
    skill_name: str | None = None
    # None passes the merged input through unchanged.
    input_schema: dict[str, Any] | None = None
    output_schema: dict[str, Any]
    timeout_s: float | None = None


StepDefinition = Annotated[
    Union[CodeStepRef, AgentStepDefinition], Field(discriminator="kind")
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
        steps: list[CodeStepRef | AgentStepDefinition] = []
        for step in spec.steps:
            if isinstance(step, CodeStep):
                steps.append(CodeStepRef(step_id=step.step_id, workflow_id=spec.workflow_id))
            elif isinstance(step, AgentStep):
                steps.append(
                    AgentStepDefinition(
                        step_id=step.step_id,
                        agent_id=step.agent_id,
                        skill_name=step.skill_name,
                        input_schema=schema_for(step.input),
                        output_schema=schema_for(step.output) or {},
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
    """A run's stored definition can't be executed."""


@dataclass(frozen=True)
class AgentRunStep:
    """An agent step ready to execute, built from its stored definition."""

    step_id: str
    agent_id: str
    skill_name: str | None
    input_schema: dict[str, Any] | None
    output_schema: dict[str, Any]
    timeout_s: float | None
    kind: str = "agent"


RunStep = Union[CodeStep, AgentRunStep]


def load_definition(raw: dict[str, Any] | None) -> WorkflowDefinition:
    """The stored definition, or ``DefinitionError`` if the run has none."""
    try:
        return WorkflowDefinition.model_validate(raw or {})
    except ValidationError as exc:
        raise DefinitionError(f"the run has no valid stored definition: {exc}") from exc


def resolve_steps(
    definition: WorkflowDefinition, registry: "WorkflowRegistry"
) -> list[RunStep]:
    """The executable steps: code references looked up, agent steps as stored."""
    steps: list[RunStep] = []
    for step in definition.steps:
        if isinstance(step, CodeStepRef):
            steps.append(_registered_code_step(step, registry))
        else:
            steps.append(
                AgentRunStep(
                    step_id=step.step_id,
                    agent_id=step.agent_id,
                    skill_name=step.skill_name,
                    input_schema=step.input_schema,
                    output_schema=step.output_schema,
                    timeout_s=step.timeout_s,
                )
            )
    return steps


def output_fields(step: RunStep) -> set[str]:
    """The top-level fields a step's output declares."""
    if isinstance(step, CodeStep):
        return set(step.output.model_fields)
    properties = step.output_schema.get("properties")
    return set(properties) if isinstance(properties, dict) else set()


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
    "StepDefinition",
    "WorkflowDefinition",
    "coerce_to_schema",
    "load_definition",
    "output_fields",
    "resolve_steps",
    "schema_for",
]
