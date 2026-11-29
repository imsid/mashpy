"""Agent registration on a host."""

from __future__ import annotations

from dataclasses import dataclass, field
import uuid
from typing import Optional

from .directory import AgentMetadata
from ..spec import AgentSpec

# Set by the serving host on each agent process, so it builds the same host id.
MASH_HOST_ID_ENV = "MASH_HOST_ID"


@dataclass(frozen=True)
class AgentRegistration:
    """One agent registered on a host.

    ``member`` agents are the ones the companion routes messages to: the
    agents the app added with ``HostBuilder.agent()``. Built-in agents (the
    companion itself, Cortex's and the eval agents) and workflow-only agents
    are registered but never routed to.
    """

    agent_id: str
    definition: AgentSpec
    metadata: Optional[AgentMetadata]
    is_workflow_agent: bool = False
    member: bool = False
    session_id: str = field(default_factory=lambda: str(uuid.uuid4()))
