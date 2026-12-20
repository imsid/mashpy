"""Agent specification contract for composing Mash agents."""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from pathlib import Path
from typing import TYPE_CHECKING, Dict, List

from mash.core.database import resolve_database_url
from mash.mcp.types import MCPServerConfig

from ..core.config import AgentConfig
from ..core.llm import LLMProvider
from ..memory.store import MemoryStore, PostgresStore
from ..skills.registry import SkillRegistry
from ..tools.registry import ToolRegistry
from ..tools.sandbox import SandboxVariable
from ..tools.web_search import WebSearchProvider

if TYPE_CHECKING:
    from ..core.context import Message
    from ..core.llm.decisions import DecisionProvider, DecisionRequest
    from .host.directory import AgentMetadata
    from .service import AgentRuntime


class AgentSpec(ABC):
    """Single-agent build contract used by the Mash SDK."""

    DEFAULT_DATA_ROOT = Path("/var/lib/mash")

    @classmethod
    def get_data_root(cls) -> Path:
        """Return the resolved persistent data root for this process."""
        raw_value = os.getenv("MASH_DATA_DIR", "").strip()
        if not raw_value:
            return cls.DEFAULT_DATA_ROOT

        data_root = Path(raw_value).expanduser()
        if data_root.is_absolute():
            return data_root.resolve()
        return (Path.cwd() / data_root).resolve()

    @abstractmethod
    def get_agent_id(self) -> str:
        """Return the stable agent id used for storage, routing, and logs."""

    def build_metadata(self) -> "AgentMetadata | None":
        """The agent's self-description, which the companion routes by.

        ``HostBuilder.agent()`` requires it. ``None``, the default, suits only
        an agent a workflow runs, which no message reaches.
        """
        return None

    def build_decider(self) -> "DecisionProvider | None":
        """The decision model the agent answers with, instead of its LLM.

        ``None``, the default, runs the agent loop on ``build_llm()``. With a
        provider, each request is one decision call: the runtime reads the
        board, calls ``build_decision_request()``, sends the request to the
        provider, and replies with the response as structured output. Such an
        agent has no tools, sandbox or MCP servers. Called once, when the
        agent's process builds its runtime.
        """
        return None

    def decision_board_messages(self) -> int | None:
        """How many board entries a decision request reads.

        The last N entries before the new message, plus the board's latest
        summary when there is one. ``None``, the default, is the whole board.
        Each decision call pays for the board it reads, so set N to bound it.
        """
        return None

    def build_decision_request(self, message: str, board: list["Message"]) -> "DecisionRequest":
        """The decision request for ``message``: its input and the questions.

        ``board`` is the board the request reads, as messages, before the new
        message. A decision agent must implement it; it runs as plain code,
        with no model call.
        """
        raise NotImplementedError(
            f"{type(self).__name__} has a decider but no build_decision_request()"
        )

    def build_memory_store(self) -> MemoryStore:
        """Construct the agent memory store.

        Requires ``MASH_DATABASE_URL`` to be set. Override this method to
        supply a custom store implementation.
        """
        memory_database_url = resolve_database_url()
        if not memory_database_url:
            raise RuntimeError(
                "MASH_DATABASE_URL is required. "
                "Set it to a Postgres connection string before starting the agent."
            )
        return PostgresStore(memory_database_url)

    @abstractmethod
    def build_tools(self) -> ToolRegistry:
        """Construct the agent tool registry."""

    @abstractmethod
    def build_skills(self) -> SkillRegistry:
        """Construct the agent skill registry."""

    @abstractmethod
    def build_llm(self) -> LLMProvider:
        """Construct the agent LLM provider."""

    @abstractmethod
    def build_agent_config(self) -> AgentConfig:
        """Construct the agent runtime configuration."""

    def get_log_destination(self) -> MemoryStore:
        """Return the MemoryStore used for structured event persistence."""
        return self.build_memory_store()

    def get_agent_data_dir(self) -> Path:
        """Return the agent-specific persistent data directory."""
        return self.get_data_root() / self.get_agent_id()

    def build_mcp_servers(self) -> List[MCPServerConfig]:
        """Build typed MCP server configs for the agent."""
        return []

    def enable_runtime_tools(self) -> bool:
        """Whether Mash runtime tools should be auto-registered."""
        return True

    def enable_sandbox(self) -> bool:
        """Whether the agent gets ``run_code``, ``sandbox_put`` and ``sandbox_get``.

        True by default: on a host with sandboxes, every agent can run code in
        the sandbox of the request's policy, unless the policy turns it off. Return False for an agent whose model should
        never reach it, such as one that reads untrusted content and holds
        credentials.
        """
        return True

    def sandbox_file_roots(self) -> List[Path]:
        """Folders on this agent's machine that ``sandbox_put`` and ``sandbox_get`` may use.

        Empty by default, and then the agent gets neither tool: only
        ``run_code``. Return absolute paths to give the agent both, confined to
        regular files inside these folders. ``/proc``, ``/sys`` and ``/dev`` are
        refused even inside a root. Have the agent's tools write the data meant
        for the sandbox into a root, and keep credentials and other secrets out
        of every root: code in the sandbox can reach the internet.
        """
        return []

    def sandbox_env(self) -> Dict[str, SandboxVariable]:
        """Variables this agent's code sees in the sandbox, by ``MASH_*`` name.

        Empty by default: the sandbox holds no secrets. ``run_code`` sends these
        with each call, so only this agent's commands see them, and the model
        reads each ``description``, never the value. Pass only what the agent's
        code needs and nothing it could misuse: the sandbox can reach the
        internet, so prefer a read-only, narrowly scoped credential.
        ``MASH_FILES_URL`` and ``MASH_PORTS_URL`` are the host's.
        """
        return {}

    def worklist_retention_days(self) -> int:
        """Days a worklist the model never removed lasts after its last write.

        30 by default. Every worklist call first deletes this agent's
        worklists, in the request's sandbox, untouched for longer.
        """
        return 30

    def browser_sites(self) -> List[str]:
        """The sites this agent may open in the browser of the request's policy.

        Empty by default, and then the agent gets no browser tools. Each entry
        is an origin, such as ``https://example.com``, whose host may start
        with ``*.`` to match the domain and its subdomains
        (``https://*.example.com``); ``"*"`` allows every site. List the sign-in
        pages the sites send users to as well. The browser holds the user's
        signed-in sessions, shared by every agent acting for them, so list
        only the sites this agent's job needs.
        """
        return []

    def build_web_search(self) -> WebSearchProvider | None:
        """Web search provider backing `web_search`/`web_fetch`.

        Returns None by default — web search stays off until a spec returns a
        provider here. There is no default provider: naming one is an explicit
        choice about which third party receives your search data. For Parallel
        AI, return `ParallelSearchProvider(api_key=...)`.
        """
        return None

    def on_startup(self, runtime: "AgentRuntime") -> None:
        """Hook called after runtime initialization."""
        del runtime

    def on_shutdown(self, runtime: "AgentRuntime") -> None:
        """Hook called before runtime cleanup."""
        del runtime


def has_decider(spec: AgentSpec) -> bool:
    """Whether the spec implements ``build_decider()``: it answers with a
    decision model. Checked without building the provider."""
    return type(spec).build_decider is not AgentSpec.build_decider


class _DecisionAgentLLM(LLMProvider):
    """A decision agent's LLM: it never makes a call."""

    @property
    def model(self) -> str:
        return "none"

    async def send(self, request):
        raise RuntimeError("a decision agent makes no LLM call")

    def set_event_logger(self, logger, agent_id: str) -> None:
        del logger, agent_id


class DecisionAgentSpec(AgentSpec):
    """The base class of an agent that answers with a decision model.

    A subclass writes ``get_agent_id()``, ``build_metadata()``,
    ``build_decider()`` and ``build_decision_request()``, and may set
    ``decision_board_messages()``. The agent has no tools, skills, sandbox or
    MCP servers, and no LLM: ``build_llm()`` returns a provider that is never
    called.
    """

    @abstractmethod
    def build_decider(self) -> "DecisionProvider":
        """The decision model the agent answers with."""

    @abstractmethod
    def build_decision_request(self, message: str, board: list["Message"]) -> "DecisionRequest":
        """The decision request for ``message``; see ``AgentSpec``."""

    def build_tools(self) -> ToolRegistry:
        return ToolRegistry()

    def build_skills(self) -> SkillRegistry:
        return SkillRegistry()

    def build_llm(self) -> LLMProvider:
        return _DecisionAgentLLM()

    def build_agent_config(self) -> AgentConfig:
        # No model reads it: the agent makes no LLM call.
        return AgentConfig(
            agent_id=self.get_agent_id(),
            system_prompt="This agent answers with a decision model.",
        )

    def enable_runtime_tools(self) -> bool:
        return False

    def enable_sandbox(self) -> bool:
        return False


__all__ = ["AgentSpec", "DecisionAgentSpec", "has_decider"]
