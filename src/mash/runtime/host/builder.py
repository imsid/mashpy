"""HostBuilder: the agents and workflows of one host."""

from __future__ import annotations

import importlib
from typing import Any

from mash.core.database import resolve_database_url
from mash.workflows import WorkflowSpec

from ..spec import AgentSpec
from .host import Host
from .directory import AgentMetadata
from .types import AgentRegistration


def load_masher_components():
    masher = importlib.import_module("mash.agents.masher")
    return (
        masher.EVAL_AGENT_ID,
        masher.EvalAgentSpec,
        masher.build_eval_agent_metadata,
        masher.EVAL_JUDGE_AGENT_ID,
        masher.EvalJudgeAgentSpec,
        masher.build_eval_judge_agent_metadata,
        masher.build_masher_workflows,
    )


class HostBuilder:
    """Builds a host: the agents and workflows the companion routes among."""

    def __init__(self) -> None:
        self._agents: list[AgentRegistration] = []
        self._workflows: list[WorkflowSpec] = []
        self._cortex: Any = None
        self._evals = False

    def agent(
        self,
        definition: AgentSpec,
        *,
        metadata: AgentMetadata,
        agent_id: str | None = None,
    ) -> "HostBuilder":
        resolved_agent_id = (agent_id or definition.get_agent_id()).strip()
        self._agents.append(
            AgentRegistration(
                agent_id=resolved_agent_id,
                definition=definition,
                metadata=metadata,
            )
        )
        return self

    def workflow(self, workflow: WorkflowSpec) -> "HostBuilder":
        self._workflows.append(workflow)
        return self

    def enable_cortex(self, *, profile_max_chars: int | None = None) -> "HostBuilder":
        """Turn on Cortex, per-app memory shared by every agent on the host.

        Agents get the request app's profile in their context and the
        read-only ``search_cortex`` tool. The host also gets ``cortex-agent``
        and the on-demand ``cortex-build`` workflow, neither of which the
        companion routes to.
        """
        from mash.agents.cortex import DEFAULT_PROFILE_MAX_CHARS, CortexSettings

        self._cortex = CortexSettings(
            profile_max_chars=profile_max_chars or DEFAULT_PROFILE_MAX_CHARS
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
                registered.definition,
                metadata=registered.metadata,
                agent_id=registered.agent_id,
                member=True,
            )
        if self._evals:
            _register_evals(host)
        for workflow in self._workflows:
            host.register_workflow(workflow, member=True)
        if self._cortex is not None:
            cortex = importlib.import_module("mash.agents.cortex")
            cortex_agent_spec = cortex.CortexAgentSpec(self._cortex)
            cortex_agent_spec.runtime_context.bind_host(host)
            host.register_agent(
                cortex_agent_spec,
                metadata=cortex.build_cortex_agent_metadata(),
                agent_id=cortex.CORTEX_AGENT_ID,
            )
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
            metadata=manager.build_workflow_manager_metadata(),
            agent_id=manager.WORKFLOW_MANAGER_AGENT_ID,
            member=True,
        )
        # The companion routes every event, so every host has it.
        companion = importlib.import_module("mash.agents.companion")
        host.register_agent(
            companion.CompanionSpec(),
            metadata=companion.build_companion_metadata(),
            agent_id=companion.COMPANION_AGENT_ID,
        )
        host.cortex = self._cortex
        return host


def _register_evals(host: Host) -> None:
    (
        eval_agent_id,
        eval_agent_spec_type,
        build_eval_agent_metadata,
        eval_judge_agent_id,
        eval_judge_agent_spec_type,
        build_eval_judge_agent_metadata,
        build_masher_workflows,
    ) = load_masher_components()
    eval_agent_spec = eval_agent_spec_type()
    eval_agent_spec.runtime_context.bind_host(host)
    host.register_agent(
        eval_agent_spec,
        metadata=build_eval_agent_metadata(),
        agent_id=eval_agent_id,
    )
    host.register_agent(
        eval_judge_agent_spec_type(),
        metadata=build_eval_judge_agent_metadata(),
        agent_id=eval_judge_agent_id,
    )
    for workflow in build_masher_workflows(eval_agent_spec):
        host.register_workflow(workflow, member=True)
