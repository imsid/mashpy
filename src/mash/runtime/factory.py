"""Agent runtime factory and configuration helpers."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

from mash.mcp.manager import MCPManager
from mash.tools.mcp import MCPToolAdapter
from mash.skills.tool import SkillTool

from ..core.agent import Agent
from ..browser.sites import check_sites, request_sites
from ..tools.browser import (
    BROWSER_HANDOFF,
    BROWSER_NAVIGATE,
    BROWSER_SAVE,
    BROWSER_UPLOAD,
    browser_tool_names,
    build_browser_tools,
    listing_sites,
)
from ..tools.ask_user import AskUserTool
from ..tools.sandbox import SANDBOX_TOOL_NAMES, build_sandbox_tools
from ..tools.worklist import WORKLIST_TOOL_NAMES, build_worklist_tools
from ..tools.runtime import RuntimeToolBuilder
from ..tools.board import board_tools

if TYPE_CHECKING:
    from .service import AgentRuntime


def is_companion(self: "AgentRuntime") -> bool:
    from mash.agents.companion import COMPANION_AGENT_ID

    return self.agent_id == COMPANION_AGENT_ID


def is_workflow_manager(self: "AgentRuntime") -> bool:
    from mash.agents.workflow_manager import WORKFLOW_MANAGER_AGENT_ID

    return self.agent_id == WORKFLOW_MANAGER_AGENT_ID


def register_sandbox_tools(self: "AgentRuntime", agent: Agent) -> None:
    """Register the sandbox tools, when the host has sandboxes."""
    if self._sandbox_tools is None:
        return
    for name in (*SANDBOX_TOOL_NAMES, *WORKLIST_TOOL_NAMES):
        if name in agent.tools:
            raise ValueError(
                f"agent '{self.agent_id}' registers its own '{name}' tool; the host "
                "provides it on the request policy's sandbox, so remove it from build_tools()"
            )
    host_api_url, token = self._sandbox_tools
    for tool in build_sandbox_tools(
        host_api_url=host_api_url,
        token=token,
        agent_id=self.agent_id,
        file_roots=self.definition.sandbox_file_roots(),
        env=self.definition.sandbox_env(),
    ):
        agent.tools.register(tool)


def request_sandbox(
    self: "AgentRuntime", policy: dict[str, Any] | None
) -> tuple[str, str] | None:
    """The host API URL and agent token that reach the request's sandbox, or None.

    None when the host has no sandboxes or the request's policy turns them off.
    """
    if self._sandbox_tools is None or not (policy or {}).get("sandbox", True):
        return None
    return self._sandbox_tools


def register_worklist_tools(
    self: "AgentRuntime",
    agent: Agent,
    *,
    app_id: str | None,
    policy_id: str | None,
    policy: dict[str, Any] | None,
) -> None:
    """Register the worklist tools for one request, when it has a sandbox."""
    sandbox = request_sandbox(self, policy)
    if sandbox is None:
        return
    host_api_url, token = sandbox
    for tool in build_worklist_tools(
        host_api_url=host_api_url,
        token=token,
        agent_id=self.agent_id,
        app_id=app_id,
        policy_id=policy_id,
        retention_days=self.definition.worklist_retention_days(),
    ):
        agent.tools.register(tool)


def register_browser_tools(self: "AgentRuntime", agent: Agent) -> None:
    """Register the browser tools, when the host has browsers and the spec lists sites."""
    if self._browser_tools is None:
        return
    for name in browser_tool_names():
        if name in agent.tools:
            raise ValueError(
                f"agent '{self.agent_id}' registers its own '{name}' tool; the host "
                "provides it on the request policy's browser, so remove it from build_tools()"
            )
    try:
        check_sites(self.definition.browser_sites())
    except ValueError as exc:
        raise ValueError(f"agent '{self.agent_id}': {exc}") from exc
    host_api_url, token = self._browser_tools
    for tool in build_browser_tools(host_api_url=host_api_url, token=token):
        agent.tools.register(tool)


def build_base_agent(self: "AgentRuntime") -> Agent:
    """The agent the runtime builds once, when it is created.

    Its tools are the spec's ``build_tools()``, the ``Skill`` tool, and later
    the sandbox and browser tools (``enable_sandbox_tools``,
    ``enable_browser_tools``) and the MCP and web search tools (``open()``).
    They live for the process and serve every request at once; the runtime
    shuts them down when it shuts down. Tools bound to one request are added
    per step by :func:`build_turn_agent`.
    """
    tools = self.definition.build_tools()
    skills = self.definition.build_skills()
    llm = self.definition.build_llm()
    llm.enable_thought_summaries()
    config = self.definition.build_agent_config()
    if config.agent_id != self.agent_id:
        raise ValueError(
            "AgentSpec.get_agent_id() must match build_agent_config().agent_id "
            f"(got {self.agent_id!r} vs {config.agent_id!r})"
        )
    agent = Agent(llm=llm, tools=tools, skills=skills, config=config)
    if config.skills_enabled and skills.list_skills() and "Skill" not in agent.tools:
        agent.tools.register(SkillTool(skills))
    agent.set_signal_collector(self.signal_collector)
    return agent


def build_turn_agent(
    self: "AgentRuntime",
    *,
    session_id: str,
    app_id: str | None = None,
    policy_id: str | None = None,
    policy: dict[str, Any] | None = None,
    parent_kind: str | None = None,
) -> Agent:
    """An agent for one step of a request, over the runtime's shared tools.

    It shares the base agent's LLM, skills and tool objects, and adds the
    tools bound to the request: the conversation tools for its session and
    app, ``search_cortex`` for its app, and the worklist tools when the
    request has a sandbox. The request's policy narrows the
    sandbox and browser tools. A request the companion routed gets
    ``read_board`` and ``search_board`` over its session. The workflow manager
    gets ``manage_workflow`` and ``compose_workflow``, which act through the
    host's workflow relay; no other agent has workflow tools. A request a workflow step started
    runs in auto mode: nobody watches it, so it gets no tool that needs a
    person.
    """
    base = self.agent
    config = replace(base.config)
    config.system_prompt = self.system_prompt

    agent = Agent(llm=base.llm, tools=base.tools.copy(), skills=base.skills, config=config)
    agent.set_signal_collector(self.signal_collector)
    chain_renderer = self.get_chain_renderer()
    if chain_renderer is not None:
        agent.set_chain_renderer(chain_renderer)
    if self.definition.enable_runtime_tools():
        configure_runtime_tools(self, agent, session_id=session_id, app_id=app_id)
    if parent_kind == "conversation":
        # A request the companion routed reads its conversation's board.
        for tool in board_tools(self.memory_store, session_id):
            agent.tools.register(tool)
    access = self.get_host_access()
    if is_workflow_manager(self) and access is not None:
        from mash.agents.workflow_manager.tools import workflow_manager_tools

        for tool in workflow_manager_tools(access.get_workflow_client(), access):
            agent.tools.register(tool)
    cortex = self.get_cortex()
    if cortex is not None and app_id:
        agent.tools.register(cortex.search_tool(app_id))
    register_worklist_tools(self, agent, app_id=app_id, policy_id=policy_id, policy=policy)
    apply_policy(self, agent, policy)
    if parent_kind == "workflow":
        drop_person_tools(agent)
    return agent


def drop_person_tools(agent: Agent) -> None:
    """Remove the tools that wait on a person: approval-gated ones, AskUser and
    browser_handoff. A workflow run's agent steps get none, since nobody
    watches a run; sign-ins happen beforehand in the session."""
    names = agent.tools.list_tools()
    for name in (
        *agent.tools.tools_requiring_approval(names),
        AskUserTool.name,
        BROWSER_HANDOFF,
    ):
        if name in agent.tools:
            agent.tools.unregister(name)


def apply_policy(self: "AgentRuntime", agent: Agent, policy: dict[str, Any] | None) -> None:
    """Narrow a turn agent's sandbox and browser tools to the request's policy.

    ``sandbox: false`` drops the sandbox tools, and ``browser_save`` and
    ``browser_upload``, which move files through the sandbox. The browser tools
    keep the sites both the agent and the policy allow, and go when none are
    left; ``browser_navigate`` lists the sites so the model knows them.
    """
    if not (policy or {}).get("sandbox", True):
        for name in (*SANDBOX_TOOL_NAMES, BROWSER_SAVE, BROWSER_UPLOAD):
            if name in agent.tools:
                agent.tools.unregister(name)
    if self._browser_tools is None or BROWSER_NAVIGATE not in agent.tools:
        return
    sites = request_sites(self.definition.browser_sites(), policy)
    if not sites:
        for name in browser_tool_names():
            if name in agent.tools:
                agent.tools.unregister(name)
        return
    agent.tools.replace(listing_sites(agent.tools.get(BROWSER_NAVIGATE), sites))


def configure_runtime_tools(
    self: "AgentRuntime",
    agent: Agent,
    *,
    session_id: str,
    app_id: str | None = None,
) -> None:
    builder = RuntimeToolBuilder(
        store=self.memory_store,
        agent_id=self.agent_id,
        session_id=session_id,
        app_id=app_id,
    )
    for tool in builder.build_tools():
        agent.tools.register(tool)


def register_mcp_tools(self: "AgentRuntime", agent: Agent) -> None:
    """Register the tools of the MCP servers and the web search provider.

    The tools come from the lists ``AgentRuntime.open()`` fetched, so building
    an agent makes no network call. An MCP server's tools are named
    ``mcp_<server>_<tool>``; the web search provider's keep their plain names
    (``web_search``, ``web_fetch``). A server that failed to connect has none.
    """
    manager = self.mcp_manager
    if manager is None:
        return
    web_search = self.get_web_search_server()
    for server_name, tools in manager.get_all_tools().items():
        plain = web_search is not None and server_name == web_search.name
        for mcp_tool in tools:
            original_name = mcp_tool["metadata"]["original_name"]
            adapter = MCPToolAdapter.from_mcp_tool(
                mcp_tool={**mcp_tool, "name": original_name} if plain else mcp_tool,
                executor=_mcp_executor(manager, server_name, original_name),
            )
            if adapter.name not in agent.tools:
                agent.tools.register(adapter)


def _mcp_executor(manager: MCPManager, server_name: str, tool_name: str):
    async def executor(args: dict[str, Any]) -> tuple[str, bool]:
        return extract_mcp_text(await manager.call_tool(server_name, tool_name, args))

    return executor


def extract_mcp_text(result: Any) -> tuple[str, bool]:
    """Extract text output and the error flag from an MCP tool result payload.

    Returns a ``(text, is_error)`` tuple. ``is_error`` mirrors the MCP
    ``isError`` field so an error the server reports is surfaced as a failed
    tool result rather than silently recorded as a success.
    """
    if isinstance(result, dict):
        is_error = bool(result.get("isError", False))
        content = result.get("content", [])
        if content and isinstance(content, list):
            texts = []
            for item in content:
                if isinstance(item, dict):
                    texts.append(item.get("text", ""))
                elif isinstance(item, str):
                    texts.append(item)
            return ("\n".join(texts) if texts else str(result)), is_error
        return str(result), is_error
    return str(result), False
