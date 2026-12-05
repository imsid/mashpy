"""The definition a run stores: serializing a spec, resolving it, schema coercion."""

from __future__ import annotations

import unittest

from pydantic import BaseModel

from mash.workflows import (
    AgentStep,
    CodeStep,
    SandboxCodeStep,
    StepContext,
    WorkflowRegistry,
    WorkflowSpec,
)
from mash.workflows.definition import (
    AgentRunStep,
    AgentStepDefinition,
    CodeStepRef,
    DefinitionError,
    SandboxStepDefinition,
    WorkflowDefinition,
    coerce_to_schema,
    load_definition,
    resolve_steps,
    validate_definition,
)


class In(BaseModel):
    n: int


class Brief(BaseModel):
    n: int
    tone: str = "plain"


class Out(BaseModel):
    text: str


def _brief(inp: In, _ctx: StepContext) -> Brief:
    return Brief(n=inp.n)


def _spec() -> WorkflowSpec:
    return WorkflowSpec(
        workflow_id="wf",
        input_model=In,
        steps=[
            CodeStep(step_id="brief", run=_brief, input=In, output=Brief),
            AgentStep(
                step_id="write",
                agent_id="writer",
                input=Brief,
                output=Out,
                skill_name="style",
                timeout_s=30,
            ),
        ],
    )


class FromSpecTests(unittest.TestCase):
    def test_code_steps_are_references_and_agent_steps_are_data(self) -> None:
        definition = WorkflowDefinition.from_spec(_spec())

        self.assertEqual(definition.steps[0], CodeStepRef(step_id="brief", workflow_id="wf"))
        agent = definition.steps[1]
        assert isinstance(agent, AgentStepDefinition)
        self.assertEqual((agent.agent_id, agent.skill_name, agent.timeout_s), ("writer", "style", 30))
        self.assertEqual(agent.input_schema, Brief.model_json_schema())
        self.assertEqual(agent.output_schema, Out.model_json_schema())
        self.assertEqual(definition.input_schema, In.model_json_schema())

    def test_it_round_trips_through_json(self) -> None:
        definition = WorkflowDefinition.from_spec(_spec())
        self.assertEqual(load_definition(definition.model_dump(mode="json")), definition)

    def test_an_empty_definition_is_rejected(self) -> None:
        with self.assertRaises(DefinitionError):
            load_definition({})


class ResolveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = WorkflowRegistry()
        self.spec = _spec()
        self.registry.register(self.spec)

    def test_code_references_resolve_to_the_registered_step(self) -> None:
        steps = resolve_steps(WorkflowDefinition.from_spec(self.spec), self.registry)

        self.assertIs(steps[0], self.spec.steps[0])
        assert isinstance(steps[1], AgentRunStep)
        self.assertEqual(steps[1].agent_id, "writer")

    def test_a_missing_code_step_is_a_definition_error(self) -> None:
        definition = WorkflowDefinition(
            workflow_id="x", steps=[CodeStepRef(step_id="nope", workflow_id="wf")]
        )
        with self.assertRaisesRegex(DefinitionError, "no longer registered"):
            resolve_steps(definition, self.registry)

    def test_a_reference_to_an_agent_step_is_a_definition_error(self) -> None:
        definition = WorkflowDefinition(
            workflow_id="x", steps=[CodeStepRef(step_id="write", workflow_id="wf")]
        )
        with self.assertRaises(DefinitionError):
            resolve_steps(definition, self.registry)


class CoerceTests(unittest.TestCase):
    def test_fills_defaults_and_drops_undeclared_fields(self) -> None:
        coerced = coerce_to_schema(
            {"n": 2, "extra": True}, Brief.model_json_schema(), label="input"
        )
        self.assertEqual(coerced, {"n": 2, "tone": "plain"})

    def test_an_open_schema_keeps_every_field(self) -> None:
        schema = {"type": "object", "properties": {"n": {"type": "integer"}}, "additionalProperties": True}
        self.assertEqual(coerce_to_schema({"n": 1, "x": 2}, schema, label="input"), {"n": 1, "x": 2})

    def test_a_mismatch_raises(self) -> None:
        with self.assertRaisesRegex(ValueError, "input does not match its schema"):
            coerce_to_schema({"n": "two"}, Brief.model_json_schema(), label="input")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()


class ValidateDefinitionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = WorkflowRegistry()
        self.registry.register(_spec())

    def _validate(self, definition: WorkflowDefinition, *, scheduled: bool = False) -> None:
        validate_definition(
            definition,
            self.registry,
            has_agent=lambda agent_id: agent_id == "writer",
            scheduled=scheduled,
        )

    def _composed(self, *steps: dict, input_schema: dict | None = None) -> WorkflowDefinition:
        return WorkflowDefinition.model_validate(
            {"workflow_id": "composed", "input_schema": input_schema, "steps": list(steps)}
        )

    def test_a_registered_definition_passes(self) -> None:
        self._validate(WorkflowDefinition.from_spec(_spec()))

    def test_an_agent_that_is_not_on_the_host_is_rejected(self) -> None:
        definition = self._composed(
            {"kind": "agent", "step_id": "a", "agent_id": "ghost", "output_schema": {}}
        )
        with self.assertRaisesRegex(DefinitionError, "agent 'ghost' is not on this host"):
            self._validate(definition)

    def test_adjacent_steps_must_fit(self) -> None:
        definition = self._composed(
            {
                "kind": "sandbox",
                "step_id": "s",
                "code": "print('{}')",
                "input_schema": {"type": "object", "required": ["price"]},
                "output_schema": {"type": "object"},
            },
            input_schema={"type": "object", "properties": {"query": {"type": "string"}}},
        )
        with self.assertRaisesRegex(DefinitionError, r"\['price'\]"):
            self._validate(definition)

    def test_an_invalid_schema_is_rejected(self) -> None:
        definition = self._composed(
            {
                "kind": "sandbox",
                "step_id": "s",
                "code": "print('{}')",
                "output_schema": {"type": "not-a-type"},
            }
        )
        with self.assertRaisesRegex(DefinitionError, "not a valid JSON schema"):
            self._validate(definition)

    def test_a_scheduled_run_needs_done_on_its_last_step(self) -> None:
        sandbox = {
            "kind": "sandbox",
            "step_id": "s",
            "code": "print('{}')",
            "output_schema": {"type": "object", "properties": {"low": {"type": "number"}}},
        }
        with self.assertRaisesRegex(DefinitionError, "'done', 'notify' or both"):
            self._validate(self._composed(sandbox), scheduled=True)
        sandbox["output_schema"]["properties"]["done"] = {"type": "boolean"}
        self._validate(self._composed(sandbox), scheduled=True)

    def test_duplicate_step_ids_are_rejected(self) -> None:
        step = {"kind": "sandbox", "step_id": "s", "code": "x", "output_schema": {}}
        with self.assertRaisesRegex(DefinitionError, "defined twice"):
            self._validate(self._composed(step, step))


class SandboxStepSpecTests(unittest.TestCase):
    def test_a_sandbox_step_serializes_as_data(self) -> None:
        output = {"type": "object", "properties": {"done": {"type": "boolean"}}}
        spec = WorkflowSpec(
            workflow_id="sb",
            steps=[SandboxCodeStep(step_id="check", code="print('{}')", output=output)],
        )

        definition = WorkflowDefinition.from_spec(spec)

        self.assertEqual(
            definition.steps[0],
            SandboxStepDefinition(step_id="check", code="print('{}')", output_schema=output),
        )
        self.assertTrue(spec.uses_agents)

    def test_a_sandbox_step_rejects_an_invalid_schema(self) -> None:
        with self.assertRaises(ValueError):
            SandboxCodeStep(step_id="x", code="pass", output={"type": 3})
