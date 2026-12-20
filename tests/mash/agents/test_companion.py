"""The companion: the built-in router of every host request."""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from mash.agents.companion import COMPANION_AGENT_ID, CompanionSpec
from mash.agents.workflow_manager import WORKFLOW_MANAGER_AGENT_ID
from mash.core.llm import AnthropicProvider
from mash.mcp.types import MCPServerConfig
from mash.runtime import AgentMetadata, HostBuilder
from mash.testing.runtime_fixtures import build_spec
from mash.tools.ask_user import AskUserTool
from mash.tools.registry import ToolRegistry


def _builder() -> HostBuilder:
    return (
        HostBuilder()
        .agent(build_spec(agent_id="pilot"))
        .agent(build_spec(agent_id="builder"))
    )


class HostAgentsTests(unittest.TestCase):
    def test_every_host_has_the_companion_and_routes_to_its_own_agents(self) -> None:
        host = _builder().build()

        members = ["pilot", "builder", WORKFLOW_MANAGER_AGENT_ID]
        self.assertEqual(host.member_agent_ids(), members)
        self.assertEqual(host.members()["agents"], members)
        self.assertIn(COMPANION_AGENT_ID, host.list_registered_agents())
        self.assertNotIn(COMPANION_AGENT_ID, host.member_agent_ids())
        self.assertIn(COMPANION_AGENT_ID, HostBuilder().build().list_registered_agents())
        # Every host has the workflow manager too, as a member.
        self.assertEqual(HostBuilder().build().member_agent_ids(), [WORKFLOW_MANAGER_AGENT_ID])

    def test_each_build_takes_a_new_host_id(self) -> None:
        first, second = _builder().build(), _builder().build()
        self.assertTrue(first.host_id)
        self.assertNotEqual(first.host_id, second.host_id)

    def test_an_agent_process_builds_the_serving_hosts_id(self) -> None:
        with patch.dict(os.environ, {"MASH_HOST_ID": "boot-1"}):
            self.assertEqual(_builder().build().host_id, "boot-1")


class CompanionSpecTests(unittest.TestCase):
    def test_spec_shape(self) -> None:
        spec = CompanionSpec()
        config = spec.build_agent_config()

        self.assertEqual(spec.get_agent_id(), "companion")
        self.assertEqual(config.agent_id, "companion")
        self.assertEqual(config.compaction_token_threshold, 100_000)
        self.assertFalse(spec.enable_sandbox())
        self.assertEqual(spec.browser_sites(), [])
        self.assertEqual(spec.build_skills().list_skills(), [])
        self.assertIn("answer", config.system_prompt)
        self.assertIn("workflow-manager", config.system_prompt)
        self.assertTrue(CompanionSpec().build_metadata().description)

    def test_low_thinking_on_gemini_only(self) -> None:
        base = {"GEMINI_API_KEY": "", "GOOGLE_API_KEY": "", "OPENAI_API_KEY": "", "ANTHROPIC_API_KEY": "", "OSS_BASE_URL": ""}
        cases = [
            ({"GEMINI_API_KEY": "k"}, {"thinking_level": "low"}),
            ({"GEMINI_API_KEY": "k", "COMPANION_AGENT_THINKING_LEVEL": "medium"}, {"thinking_level": "medium"}),
            ({"GEMINI_API_KEY": "k", "COMPANION_AGENT_THINKING_LEVEL": ""}, {}),
            ({"OPENAI_API_KEY": "k"}, {}),
            ({"ANTHROPIC_API_KEY": "k"}, {}),
            ({}, {}),
        ]
        for env, expected in cases:
            with self.subTest(env=env), patch.dict(os.environ, {**base, **env}):
                os.environ.pop("COMPANION_AGENT_THINKING_LEVEL", None) if "COMPANION_AGENT_THINKING_LEVEL" not in env else None
                self.assertEqual(CompanionSpec().build_agent_config().provider_options, expected)

    def test_model_override(self) -> None:
        env = {
            "ANTHROPIC_API_KEY": "k",
            "OPENAI_API_KEY": "",
            "GEMINI_API_KEY": "",
            "GOOGLE_API_KEY": "",
            "COMPANION_AGENT_ANTHROPIC_MODEL": "claude-test",
        }
        with patch.dict(os.environ, env):
            llm = CompanionSpec().build_llm()
        self.assertIsInstance(llm, AnthropicProvider)
        self.assertEqual(llm.model, "claude-test")


class _Custom(CompanionSpec):
    def get_agent_id(self) -> str:
        return "front-desk"


class _WithTools(CompanionSpec):
    def build_tools(self) -> ToolRegistry:
        tools = ToolRegistry()
        tools.register(AskUserTool())
        return tools


class _WithRuntimeTools(CompanionSpec):
    def enable_runtime_tools(self) -> bool:
        return True


class _WithSandbox(CompanionSpec):
    def enable_sandbox(self) -> bool:
        return True


class _WithMCP(CompanionSpec):
    def build_mcp_servers(self) -> list[MCPServerConfig]:
        return [MCPServerConfig(name="docs", url="http://127.0.0.1:1/mcp")]


class CustomCompanionBuildTests(unittest.TestCase):
    def test_a_custom_companion_is_registered_as_the_companion(self) -> None:
        custom = _Custom()
        host = _builder().companion(custom).build()

        self.assertIs(host.get_registered_agent_spec(COMPANION_AGENT_ID), custom)
        self.assertNotIn("front-desk", host.list_registered_agents())
        self.assertIsInstance(
            HostBuilder().build().get_registered_agent_spec(COMPANION_AGENT_ID), CompanionSpec
        )

    def test_the_companion_is_set_once_and_must_be_a_companion_spec(self) -> None:
        with self.assertRaisesRegex(ValueError, "already set"):
            HostBuilder().companion(_Custom()).companion(_Custom())
        with self.assertRaises(TypeError):
            HostBuilder().companion(build_spec(agent_id="pilot"))  # type: ignore[arg-type]

    def test_a_companion_with_tools_is_refused(self) -> None:
        for spec in (_WithTools(), _WithRuntimeTools(), _WithSandbox(), _WithMCP()):
            with self.subTest(spec=type(spec).__name__), self.assertRaisesRegex(ValueError, "no tools"):
                HostBuilder().companion(spec).build()


class AgentMetadataTests(unittest.TestCase):
    def test_an_agent_takes_its_metadata_from_its_spec(self) -> None:
        spec = build_spec(agent_id="pilot")
        host = HostBuilder().agent(spec).build()
        self.assertIs(host.get_agent_metadata("pilot"), spec.build_metadata())

    def test_an_agent_without_metadata_is_refused(self) -> None:
        spec = build_spec(agent_id="pilot")
        spec.build_metadata = lambda: None  # type: ignore[method-assign]
        with self.assertRaisesRegex(ValueError, "has no metadata"):
            HostBuilder().agent(spec).build()

    def test_examples_must_be_non_empty(self) -> None:
        with self.assertRaisesRegex(ValueError, "examples"):
            AgentMetadata(
                display_name="Pilot",
                description="Flies.",
                capabilities=["flying"],
                usage_guidance="Flying.",
                examples=["fly", " "],
            )

    def test_the_workflow_manager_is_always_visible(self) -> None:
        host = _builder().build()
        self.assertTrue(host.get_agent_metadata(WORKFLOW_MANAGER_AGENT_ID).companion_visible)


# --- workflows ---------------------------------------------------------------

from pydantic import BaseModel, Field  # noqa: E402

from mash.workflows import CodeStep, StepContext, WorkflowSpec  # noqa: E402


class ChangelogIn(BaseModel):
    versions: int = Field(1, ge=1, le=10)


class ChangelogOut(BaseModel):
    summary: str


def _changelog(inp: ChangelogIn, ctx: StepContext) -> ChangelogOut:
    return ChangelogOut(summary=f"{inp.versions} releases")


def _workflow(workflow_id: str = "changelog") -> WorkflowSpec:
    return WorkflowSpec(
        workflow_id=workflow_id,
        input_model=ChangelogIn,
        steps=[CodeStep(step_id="read", run=_changelog, input=ChangelogIn, output=ChangelogOut)],
        metadata={"display_name": "Changelog summary", "description": "Summarizes releases."},
    )


class CompanionWorkflowTests(unittest.TestCase):
    def test_the_members_are_the_apps_workflows_and_the_eval_workflows(self) -> None:
        host = (
            _builder()
            .enable_evals()
            .enable_cortex()
            .workflow(_workflow())
            .build()
        )
        workflows = host.member_workflow_ids()
        self.assertIn("run-experiment", workflows)
        self.assertIn("changelog", workflows)
        # Cortex's build workflow and the eval agents are not routed to.
        self.assertNotIn("cortex-build", workflows)
        self.assertEqual(host.member_agent_ids(), ["pilot", "builder", WORKFLOW_MANAGER_AGENT_ID])


if __name__ == "__main__":
    unittest.main()
