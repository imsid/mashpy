"""HostBuilder: the agents and workflows of one host."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from mash.core.database import resolve_database_url
from mash.workflows import WorkflowSpec

from ..spec import AgentSpec, has_decider
from .host import Host
from .types import AgentRegistration

if TYPE_CHECKING:
    from mash.agents.companion import CompanionSpec


def load_masher_components():
    masher = importlib.import_module("mash.agents.masher")
    return (
        masher.EVAL_AGENT_ID,
        masher.EvalAgentSpec,
        masher.EVAL_JUDGE_AGENT_ID,
        masher.EvalJudgeAgentSpec,
        masher.build_masher_workflows,
    )


class HostBuilder:
    """Builds a host: the agents and workflows the companion routes among."""

    def __init__(self) -> None:
        self._agents: list[AgentRegistration] = []
        self._workflows: list[WorkflowSpec] = []
        self._cortex: Any = None
        self._evals = False
        self._companion: Any = None

    def agent(self, definition: AgentSpec, *, agent_id: str | None = None) -> "HostBuilder":
        """Add a member agent: one the companion routes to.

        Its spec's ``build_metadata()`` describes it to the companion and is
        required. A spec that implements ``build_decider()`` answers with a
        decision model and has no tools: the build refuses one with tools,
        runtime tools, a sandbox or MCP servers.
        """
        resolved_agent_id = (agent_id or definition.get_agent_id()).strip()
        if has_decider(definition):
            _check_no_tools(definition, f"decision agent '{resolved_agent_id}'")
        self._agents.append(
            AgentRegistration(
                agent_id=resolved_agent_id,
                definition=definition,
                metadata=definition.build_metadata(),
            )
        )
        return self

    def companion(self, definition: "CompanionSpec") -> "HostBuilder":
        """Use ``definition`` as the host's companion instead of the default.

        It is registered as ``companion`` whatever its ``get_agent_id()``
        returns. It has no tools: the build refuses one with tools, runtime
        tools, a sandbox or MCP servers.
        """
        from mash.agents.companion import CompanionSpec

        if not isinstance(definition, CompanionSpec):
            raise TypeError("the companion must be a CompanionSpec")
        if self._companion is not None:
            raise ValueError("the host's companion is already set")
        self._companion = definition
        return self

    def workflow(self, workflow: WorkflowSpec) -> "HostBuilder":
        self._workflows.append(workflow)
        return self

    def enable_cortex(
        self,
        *,
        profile_max_chars: int | None = None,
        curator_guidance: str | None = None,
    ) -> "HostBuilder":
        """Turn on Cortex, per-app memory shared by every agent on the host.

        Agents get the request app's profile in their context and the
        read-only ``search_cortex`` tool. The host also gets ``cortex-agent``
        and the on-demand ``cortex-build`` workflow, neither of which the
        companion routes to.

        ``curator_guidance`` is added to the curator's prompt: the app's own
        rules for what builds keep in the entries and the profile.
        """
        from mash.agents.cortex import DEFAULT_PROFILE_MAX_CHARS, CortexSettings

        self._cortex = CortexSettings(
            profile_max_chars=profile_max_chars or DEFAULT_PROFILE_MAX_CHARS,
            curator_guidance=curator_guidance,
        )
        return self

    def enable_evals(self) -> "HostBuilder":
        """Turn on masher's evals: ``eval-agent``, ``eval-judge-agent``, and
        the ``gen-synthetic-evals`` and ``run-experiment`` workflows, which
        the companion routes to.
        """
        self._evals = True
        return self

    def build(self) -> Host:
        host = Host(runtime_database_url=resolve_database_url())
        for registered in self._agents:
            host.register_agent(
                registered.definition, agent_id=registered.agent_id, member=True
            )
        if self._evals:
            _register_evals(host)
        for workflow in self._workflows:
            host.register_workflow(workflow, member=True)
        if self._cortex is not None:
            cortex = importlib.import_module("mash.agents.cortex")
            cortex_agent_spec = cortex.CortexAgentSpec(self._cortex)
            cortex_agent_spec.runtime_context.bind_host(host)
            host.register_agent(cortex_agent_spec, agent_id=cortex.CORTEX_AGENT_ID)
            host.register_workflow(
                cortex.build_cortex_build_workflow(cortex_agent_spec.runtime_context)
            )
        # The workflow manager runs, schedules and composes the host's
        # workflows. It is a member, so the companion routes to it like any
        # agent; it reads the host as built, so it goes after the app's agents
        # and workflows.
        manager = importlib.import_module("mash.agents.workflow_manager")
        host.register_agent(
            manager.WorkflowManagerSpec(host),
            agent_id=manager.WORKFLOW_MANAGER_AGENT_ID,
            member=True,
        )
        # The companion routes every event, so every host has it: the app's,
        # or the default.
        companion = importlib.import_module("mash.agents.companion")
        companion_spec = self._companion or companion.CompanionSpec()
        _check_no_tools(companion_spec, "the companion")
        host.register_agent(companion_spec, agent_id=companion.COMPANION_AGENT_ID)
        host.cortex = self._cortex
        return host


def _register_evals(host: Host) -> None:
    (
        eval_agent_id,
        eval_agent_spec_type,
        eval_judge_agent_id,
        eval_judge_agent_spec_type,
        build_masher_workflows,
    ) = load_masher_components()
    eval_agent_spec = eval_agent_spec_type()
    eval_agent_spec.runtime_context.bind_host(host)
    host.register_agent(eval_agent_spec, agent_id=eval_agent_id)
    host.register_agent(eval_judge_agent_spec_type(), agent_id=eval_judge_agent_id)
    for workflow in build_masher_workflows(eval_agent_spec):
        host.register_workflow(workflow, member=True)


def _check_no_tools(spec: AgentSpec, name: str) -> None:
    """The companion and decision agents make one call with no tools; refuse a
    spec that has any."""
    if spec.enable_runtime_tools() or spec.enable_sandbox():
        raise ValueError(f"{name} has no tools: runtime tools and sandbox must be off")
    if spec.build_mcp_servers():
        raise ValueError(f"{name} has no tools: it takes no MCP servers")
    if spec.build_tools().list_tools():
        raise ValueError(f"{name} has no tools: build_tools() must be empty")
