"""The workflow manager: the built-in agent that runs, schedules and composes a host's workflows."""

from .spec import WORKFLOW_MANAGER_AGENT_ID, WorkflowManagerSpec, build_workflow_manager_metadata

__all__ = ["WORKFLOW_MANAGER_AGENT_ID", "WorkflowManagerSpec", "build_workflow_manager_metadata"]
