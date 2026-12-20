"""The built-in workflow manager, which runs, schedules and composes a host's workflows."""

from __future__ import annotations

from typing import Any

from mash.core.config import AgentConfig
from mash.core.llm import LLMProvider
from mash.runtime.host.directory import AgentMetadata
from mash.runtime.spec import AgentSpec
from mash.skills.registry import SkillRegistry
from mash.tools.ask_user import AskUserTool
from mash.tools.registry import ToolRegistry

from .prompt import manager_prompt

WORKFLOW_MANAGER_AGENT_ID = "workflow-manager"


class WorkflowManagerSpec(AgentSpec):
    """A normal agent over the host's workflows.

    Its tools (``manage_workflow``, ``compose_workflow``) act through the
    host's workflow relay and are bound per request by the runtime; the spec
    adds ``AskUser``. Its system prompt is built from ``host`` once per
    process, so it is the same for every request on the host.
    """

    def __init__(self, host: Any) -> None:
        self._host = host

    def get_agent_id(self) -> str:
        return WORKFLOW_MANAGER_AGENT_ID

    def build_metadata(self) -> AgentMetadata:
        return AgentMetadata(
            display_name="Workflow manager",
            description=(
                "Runs the host's workflows, sets up schedules and watches, writes new "
                "workflows from the host's agents, and reports on runs when they end."
            ),
            capabilities=[
                "run a workflow",
                "schedules and watches",
                "compose a multi-step workflow",
                "workflow run status and results",
            ],
            usage_guidance=(
                "Route here a request to run one of the workflows, to set up work that "
                "repeats or watches for something, for a multi-step job no single agent "
                "does, or about this conversation's workflow runs and schedules."
            ),
        )

    def build_tools(self) -> ToolRegistry:
        tools = ToolRegistry()
        tools.register(AskUserTool())
        return tools

    def build_skills(self) -> SkillRegistry:
        return SkillRegistry()

    def build_llm(self) -> LLMProvider:
        # The companion's model: the same provider selection and
        # COMPANION_AGENT_<PROVIDER>_MODEL overrides.
        from mash.agents.companion.spec import _UnconfiguredLLM
        from mash.agents.masher.spec import _build_eval_llm, _select_eval_agent_provider_kind

        if _select_eval_agent_provider_kind() is None:
            return _UnconfiguredLLM()
        return _build_eval_llm(
            agent_id=WORKFLOW_MANAGER_AGENT_ID, prefix="COMPANION_AGENT", label="workflow manager"
        )

    def build_agent_config(self) -> AgentConfig:
        return AgentConfig(agent_id=WORKFLOW_MANAGER_AGENT_ID, system_prompt=self._prompt())

    def _prompt(self) -> str:
        registry = self._host.get_workflow_registry()
        workflows = [registry.get(w) for w in self._host.member_workflow_ids()]
        agents = [
            (agent_id, self._host.get_agent_metadata(agent_id))
            for agent_id in self._host.member_agent_ids()
            if agent_id != WORKFLOW_MANAGER_AGENT_ID
        ]
        return manager_prompt(workflows=workflows, agents=agents)

    def enable_runtime_tools(self) -> bool:
        return False

    def enable_sandbox(self) -> bool:
        return False


__all__ = ["WORKFLOW_MANAGER_AGENT_ID", "WorkflowManagerSpec"]
