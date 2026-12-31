"""The deployed host: agent registrations, their processes' clients, and workflows."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from dataclasses import asdict
from typing import TYPE_CHECKING, Any, Dict

from mash.core.database import resolve_database_url
from mash.logging import set_host_id
from mash.memory.store import MemoryStore, PostgresStore
from mash.policies import PolicyNotFoundError, PolicyStore
from mash.sessions import EventService, EventStore
from mash.workflows import AgentStep, CodeStep, WorkflowRegistry, WorkflowService, WorkflowSpec
from mash.workflows.runs import resolve_runner_id
from mash.workflows.store import WorkflowStore

from ..client import (
    AgentClient,
    AgentClientError,
    AgentClientLike,
    AgentUnavailableError,
)
from ..events import PostgresRuntimeStore, RuntimeStore
from ..spec import AgentSpec, DecisionAgentSpec, has_decider
from .processes import STATUS_RUNNING, STATUS_UNAVAILABLE, AgentProvider
from .directory import AgentMetadata
from .types import MASH_HOST_ID_ENV, AgentRegistration

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from mash.browser.manager import BrowserManager
    from mash.sandbox.manager import SandboxManager


class Host:
    """A deployed host: its agents, its workflows, and what they run on.

    The host is the unit of deploy. ``HostBuilder.build()`` returns one and
    ``mash host serve`` serves it; the companion routes every event among its
    member agents and workflows.

    ``host_id`` is internal: a fresh id per build, stamped on the sessions,
    events and requests this host writes so a reader can tell which boot
    handled them. An agent process builds the same host again and takes the
    serving host's id from ``MASH_HOST_ID``. Clients never send it, and
    nothing looks a session up by it.

    Every agent runs in its own process. ``start()`` asks the agent provider
    to start each agent and registers an ``AgentClient`` for it; the host
    itself runs no agent runtimes.
    """

    def __init__(
        self,
        *,
        host_id: str | None = None,
        runtime_database_url: str | None = None,
        runner_id: str | None = None,
    ) -> None:
        self.host_id = resolve_host_id(host_id)
        self.runner_id = resolve_runner_id(runner_id)
        self.runtime_database_url = str(runtime_database_url or "").strip() or None
        self._registered: Dict[str, AgentRegistration] = {}
        self._agent_provider: AgentProvider | None = None
        self._sandboxes: SandboxManager | None = None
        self._browsers: BrowserManager | None = None
        self._clients: Dict[str, AgentClientLike] = {}
        self._model_settings: Dict[str, dict[str, Any]] = {}
        self._shared_runtime_store: RuntimeStore | None = None
        self._shared_memory_store: MemoryStore | None = None
        self._shared_workflow_store: WorkflowStore | None = None
        self._policy_store: PolicyStore | None = None
        self._event_service: EventService | None = None
        self._workflow_registry = WorkflowRegistry()
        self._member_workflow_ids: list[str] = []
        # CortexSettings when HostBuilder.enable_cortex() was called. Each
        # agent process imports the same host and reads it in build_agent_server.
        self.cortex: Any = None
        self._workflow_service = WorkflowService(
            self._workflow_registry,
            self,
            runner_id=self.runner_id,
        )

    def configure_runtime_database_url(self, database_url: str | None) -> None:
        value = str(database_url or "").strip()
        self.runtime_database_url = value or None

    def configure_agent_provider(self, provider: AgentProvider) -> None:
        """Set the provider that runs this host's agents.

        The host owns it from here and closes it in ``close()``.
        """
        if self._clients:
            raise RuntimeError("agent provider must be configured before start()")
        self._agent_provider = provider

    def has_agent_provider(self) -> bool:
        return self._agent_provider is not None

    def configure_sandboxes(self, sandboxes: "SandboxManager") -> None:
        """Set where agents' code runs: the sandbox of each request's policy.

        Without sandboxes, agents get no sandbox tools. The host owns the
        manager from here and closes it in ``close()``.
        """
        if self._clients:
            raise RuntimeError("sandboxes must be configured before start()")
        self._sandboxes = sandboxes

    def get_sandboxes(self) -> "SandboxManager | None":
        return self._sandboxes

    def configure_browsers(self, browsers: "BrowserManager") -> None:
        """Set where agents browse: the browser of each request's policy.

        Without browsers, agents get no browser tools. The host owns the
        manager from here and closes it in ``close()``.
        """
        if self._clients:
            raise RuntimeError("browsers must be configured before start()")
        self._browsers = browsers

    def get_browsers(self) -> "BrowserManager | None":
        return self._browsers

    def wants_browsers(self) -> bool:
        """Whether any registered agent lists sites to browse."""
        return any(
            registration.definition.browser_sites()
            for registration in self._registered.values()
        )

    def register_agent(
        self,
        definition: AgentSpec,
        *,
        agent_id: str | None = None,
        member: bool = False,
    ) -> str:
        """Register an agent with its spec's metadata; a ``member`` is one the
        companion routes to."""
        resolved_agent_id = (agent_id or definition.get_agent_id()).strip()
        if not resolved_agent_id:
            raise ValueError("agent_id is required")
        if resolved_agent_id in self._registered:
            raise ValueError(f"agent '{resolved_agent_id}' is already registered")
        metadata = definition.build_metadata()
        if metadata is None:
            raise ValueError(
                f"agent '{resolved_agent_id}' has no metadata: its spec's "
                "build_metadata() must return AgentMetadata"
            )

        self._registered[resolved_agent_id] = AgentRegistration(
            agent_id=resolved_agent_id,
            definition=definition,
            metadata=metadata,
            member=member,
        )
        return resolved_agent_id

    def register_workflow_agent(
        self,
        definition: AgentSpec,
        *,
        agent_id: str | None = None,
    ) -> str:
        resolved_agent_id = (agent_id or definition.get_agent_id()).strip()
        if not resolved_agent_id:
            raise ValueError("agent_id is required")
        if resolved_agent_id in self._registered:
            raise ValueError(f"agent '{resolved_agent_id}' is already registered")

        self._registered[resolved_agent_id] = AgentRegistration(
            agent_id=resolved_agent_id,
            definition=definition,
            metadata=None,
            is_workflow_agent=True,
        )
        return resolved_agent_id

    def member_agent_ids(self) -> list[str]:
        """The agents the companion routes to, in registration order."""
        return [
            agent_id
            for agent_id, registered in self._registered.items()
            if registered.member
        ]

    def member_workflow_ids(self) -> list[str]:
        """The workflows the companion routes to, in registration order."""
        return list(self._member_workflow_ids)

    def members(self) -> dict[str, Any]:
        """What the companion routes among: the host's id, agents and workflows."""
        return {
            "host_id": self.host_id,
            "agents": self.member_agent_ids(),
            "workflows": self.member_workflow_ids(),
        }

    def describe(self) -> dict[str, Any]:
        """The host's id, its member agents with their metadata, and its workflows."""

        def _member(agent_id: str) -> dict[str, Any]:
            metadata = self.get_agent_metadata(agent_id)
            return {
                "agent_id": agent_id,
                "metadata": asdict(metadata) if metadata is not None else None,
            }

        return {
            "host_id": self.host_id,
            "agents": [_member(agent_id) for agent_id in self.member_agent_ids()],
            "workflows": self.member_workflow_ids(),
        }

    def snapshot_agent_specs(self) -> dict[str, dict[str, Any]]:
        """Capture the current AgentSpec of the companion and every member agent.

        Used by eval scoring to record on the experiment what was actually
        evaluated. Best-effort: an agent whose spec can't be built (e.g. missing
        provider credentials) contributes an empty entry rather than failing the
        whole snapshot.
        """
        from mash.agents.companion import COMPANION_AGENT_ID

        agent_ids = [COMPANION_AGENT_ID, *self.member_agent_ids()]
        return {agent_id: self._snapshot_agent_spec(agent_id) for agent_id in agent_ids}

    def _snapshot_agent_spec(self, agent_id: str) -> dict[str, Any]:
        spec = self.get_registered_agent_spec(agent_id)
        if spec is None:
            return {}
        snapshot: dict[str, Any] = {"agent_id": agent_id}
        try:
            config = spec.build_agent_config()
            system_prompt = config.system_prompt
            snapshot["system_prompt"] = (
                system_prompt
                if isinstance(system_prompt, str)
                else json.dumps(system_prompt, ensure_ascii=True, sort_keys=True)
            )
            snapshot["max_steps"] = config.max_steps
            snapshot["max_tokens"] = config.max_tokens
            snapshot["temperature"] = config.temperature
        except Exception:  # pragma: no cover - defensive
            pass
        try:
            snapshot["tools"] = sorted(spec.build_tools().list_tools())
        except Exception:  # pragma: no cover - defensive
            pass
        try:
            snapshot["skills"] = sorted(s.name for s in spec.build_skills().list_skills())
        except Exception:  # pragma: no cover - defensive
            pass
        try:
            snapshot["model"] = getattr(spec.build_llm(), "model", None)
        except Exception:  # pragma: no cover - defensive
            pass
        return snapshot

    async def submit_request(
        self,
        *,
        message: str,
        session_id: str,
        app_id: str,
        policy_id: str,
        structured_output: Any = None,
        context: str | None = None,
        metadata: dict[str, Any] | None = None,
        traceparent: str | None = None,
        tracestate: str | None = None,
        request_id: str | None = None,
        policy: dict[str, Any] | None = None,
        source: str | None = None,
        route_to: str | None = None,
        loop: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Submit a request to the host's companion.

        ``policy`` is the snapshot to run under; without it the policy is read
        now. A known ``request_id`` returns the existing request. ``source``
        is who posted the event (``user`` or ``workflow``). ``route_to`` is a
        member agent the poster named: the companion routes to it without
        classifying the message. ``loop`` is a later decision's place in its
        message's loop (``mash.sessions.loop``). Raises
        ``PolicyNotFoundError`` for an unknown policy.
        """
        from mash.agents.companion import COMPANION_AGENT_ID

        if policy is None:
            policy = await self.read_policy(policy_id)
        request_id = await self.get_client(COMPANION_AGENT_ID).post_request(
            message,
            session_id=session_id,
            structured_output=structured_output,
            metadata=metadata,
            context=context,
            app_id=app_id,
            policy_id=policy_id,
            policy=policy,
            request_id=request_id,
            traceparent=traceparent,
            tracestate=tracestate,
            source=source,
            route_to=route_to,
            loop=loop,
        )
        return {
            "request_id": request_id,
            "agent_id": COMPANION_AGENT_ID,
            "session_id": session_id,
            "app_id": app_id,
            "policy_id": policy_id,
            "status": "accepted",
        }

    async def cancel_with_children(self, agent_id: str, request_id: str) -> dict[str, Any]:
        """Cancel a request through its agent, then its running children: for a
        message's first companion request, whichever request of its loop runs.

        A companion request that has handed its message off isn't cancelled
        itself: it ends with ``routed``, and the event ends as its child does.

        Each child is cancelled through the client for its own agent. Every
        request of a loop is a child of its first, so there is no further level
        to walk; the children are read again after each round, since a decision
        may have handed off meanwhile. A child that fails to cancel is skipped:
        the parent is already cancelled. The parent's errors propagate.
        """
        result = await self.get_client(agent_id).cancel_request(request_id)
        store = self.get_runtime_store()
        if store is None:
            return result
        tried: set[str] = set()
        while True:
            running = await store.list_child_requests(request_id, status="running")
            children = [c for c in running if c["request_id"] not in tried]
            if not children:
                return result
            for child in children:
                tried.add(child["request_id"])
                child_agent_id = child.get("agent_id")
                if not child_agent_id:
                    continue
                try:
                    await self.get_client(child_agent_id).cancel_request(child["request_id"])
                except ValueError:
                    continue
                except AgentClientError as exc:
                    logger.warning(
                        "could not cancel child request %s of %s: %s",
                        child["request_id"],
                        request_id,
                        exc,
                    )

    async def read_policy(self, policy_id: str) -> dict[str, Any]:
        """The policy's document, the snapshot a request or run takes.

        Raises ``PolicyNotFoundError`` when there is no such policy.
        """
        store = self._policy_store
        if store is None:
            raise RuntimeError("the host is not started")
        record = await store.get(policy_id)
        if record is None:
            raise PolicyNotFoundError(policy_id)
        return record.policy.model_dump()

    def register_workflow(self, workflow: WorkflowSpec, *, member: bool = False) -> None:
        """Register a workflow; a ``member`` is one the companion routes to."""
        self._ensure_workflow_task_agents(workflow)
        self._workflow_registry.register(workflow)
        if member:
            self._member_workflow_ids.append(workflow.workflow_id)

    def require_agent(self, agent_id: str) -> str:
        """Return the registered agent id, or raise ``ValueError`` if unknown."""
        resolved_agent_id = str(agent_id or "").strip()
        if resolved_agent_id not in self._registered:
            raise ValueError(f"agent '{resolved_agent_id}' is not registered")
        return resolved_agent_id

    def get_agent_model_settings(self, agent_id: str) -> dict[str, Any]:
        """The agent's ``model``, ``max_steps`` and
        ``compaction_token_threshold``, read from its spec once.

        ``model_kind`` is ``decision`` for a spec that implements
        ``build_decider()``, with the decider's model in ``decision_model``,
        and ``llm`` otherwise. A decision agent's ``model`` is None: it has no
        LLM. The companion with a decider keeps its LLM in ``model``, which
        writes board summaries.

        Best-effort like ``_snapshot_agent_spec``: a value the spec can't build
        (e.g. missing provider credentials) is None.
        """
        resolved_agent_id = self.require_agent(agent_id)
        cached = self._model_settings.get(resolved_agent_id)
        if cached is not None:
            return cached
        spec = self._registered[resolved_agent_id].definition
        decision = has_decider(spec)
        settings: dict[str, Any] = {
            "model": None,
            "model_kind": "decision" if decision else "llm",
            "decision_model": None,
            "max_steps": None,
            "compaction_token_threshold": None,
        }
        try:
            config = spec.build_agent_config()
            settings["max_steps"] = config.max_steps
            settings["compaction_token_threshold"] = config.compaction_token_threshold
        except Exception:  # pragma: no cover - defensive
            pass
        try:
            if not isinstance(spec, DecisionAgentSpec):
                settings["model"] = getattr(spec.build_llm(), "model", None)
        except Exception:  # pragma: no cover - defensive
            pass
        if decision:
            try:
                decider = spec.build_decider()
                settings["decision_model"] = getattr(decider, "model", None) if decider else None
            except Exception:  # pragma: no cover - defensive
                pass
        self._model_settings[resolved_agent_id] = settings
        return settings

    def get_registered_agent_spec(self, agent_id: str) -> AgentSpec | None:
        registered = self._registered.get(str(agent_id or "").strip())
        return registered.definition if registered is not None else None

    def get_agent_metadata(self, agent_id: str) -> AgentMetadata | None:
        registered = self._registered.get(str(agent_id or "").strip())
        return registered.metadata if registered is not None else None

    async def start(self) -> None:
        if self._clients:
            return
        # What this process writes is stamped with the host's id.
        set_host_id(self.host_id)
        if not self.runtime_database_url:
            self.runtime_database_url = resolve_database_url()
        if not self.runtime_database_url:
            raise RuntimeError("MASH_DATABASE_URL is required to start hosted Mash runtimes")
        try:
            shared_runtime_store = PostgresRuntimeStore(self.runtime_database_url)
            shared_memory_store = PostgresStore(self.runtime_database_url)
            shared_workflow_store = WorkflowStore(self.runtime_database_url)
            policy_store = PolicyStore(self.runtime_database_url)
            event_store = EventStore(self.runtime_database_url, policy_store)
            self._event_service = EventService(self, event_store)
            self._shared_runtime_store = shared_runtime_store
            self._shared_memory_store = shared_memory_store
            self._shared_workflow_store = shared_workflow_store
            self._policy_store = policy_store
            await shared_runtime_store.open()
            await shared_memory_store.open()
            await shared_workflow_store.open()
            await policy_store.open()
            await event_store.open()
            # The host's connection pool plus one per agent process.
            await shared_runtime_store.check_connection_budget(
                processes=len(self._registered) + 1
            )
            if self._sandboxes is not None:
                await self._sandboxes.start()
            if self._browsers is not None:
                await self._browsers.start()

            if self._registered:
                if self._agent_provider is None:
                    raise RuntimeError(
                        "an agent provider is required to start a host with agents"
                    )
                endpoints = await asyncio.gather(
                    *(self._agent_provider.ensure(agent_id) for agent_id in self._registered)
                )
                for endpoint in endpoints:
                    self._clients[endpoint.agent_id] = AgentClient(
                        endpoint.base_url, endpoint.agent_id, token=endpoint.token
                    )
                down = [a for a in self._registered if self.agent_status(a) != STATUS_RUNNING]
                if down:
                    logger.error(
                        "the host runs without %s: not started, see the agent's output; "
                        "it is tried again until it starts",
                        ", ".join(f"'{agent_id}'" for agent_id in down),
                    )
        except Exception:
            await self.close()
            raise

    def get_client(self, agent_id: str) -> AgentClientLike:
        client = self._clients.get(agent_id)
        if client is None:
            raise ValueError(f"agent client '{agent_id}' is not registered")
        return client

    def agent_status(self, agent_id: str) -> str:
        """``running``, ``starting`` or ``unavailable``."""
        resolved_agent_id = self.require_agent(agent_id)
        status = (
            self._agent_provider.status(resolved_agent_id)
            if self._agent_provider is not None
            else None
        )
        return status or STATUS_UNAVAILABLE

    def get_runtime_store(self) -> RuntimeStore | None:
        """Shared runtime event store, or None before the host is started."""
        return self._shared_runtime_store

    def get_memory_store(self, agent_id: str) -> MemoryStore | None:
        """The host's shared memory store if ``agent_id`` uses it.

        None before the host is started, or for an agent that overrides
        ``build_memory_store()``; that store lives only in the agent's runtime.
        """
        spec = self.get_registered_agent_spec(agent_id)
        if spec is None or not _uses_default_memory_store(spec):
            return None
        return self._shared_memory_store

    def get_workflow_store(self) -> WorkflowStore | None:
        """Shared workflow run/step store, or None before the host is started."""
        return self._shared_workflow_store

    def get_policy_store(self) -> PolicyStore | None:
        """The policies table, or None before the host is started."""
        return self._policy_store

    def get_event_service(self) -> EventService | None:
        """The session queues, or None before the host is started."""
        return self._event_service

    async def start_events(self) -> None:
        """Watch started events and dequeue queued ones; after ``start()``."""
        if self._event_service is not None:
            await self._event_service.start()

    def get_workflow_registry(self) -> WorkflowRegistry:
        return self._workflow_registry

    async def recover_workflow_runs(self) -> None:
        """Continue the runs this deployment left unfinished.

        Call it once the host has started and whatever its code steps use is
        bound; the API server does so at the end of startup.
        """
        await self._workflow_service.recover()

    def get_workflow_service(self) -> WorkflowService:
        return self._workflow_service

    def list_registered_agents(self) -> list[str]:
        """Every registered agent, workflow-only agents included."""
        return list(self._registered)

    def list_agents(self) -> list[str]:
        return [
            agent_id
            for agent_id, registered in self._registered.items()
            if not registered.is_workflow_agent
        ]

    def describe_agents(self) -> list[dict[str, object]]:
        described: list[dict[str, object]] = []
        for registered in self._registered.values():
            if registered.is_workflow_agent:
                continue
            described.append(
                {
                    "agent_id": registered.agent_id,
                    "metadata": (
                        asdict(registered.metadata)
                        if registered.metadata is not None
                        else None
                    ),
                    "status": self.agent_status(registered.agent_id),
                    "model": self._described_model(registered.agent_id),
                }
            )
        return described

    def _described_model(self, agent_id: str) -> dict[str, Any]:
        """``kind`` (``decision`` or ``llm``), ``name``, the model a request
        calls, and ``llm``, the LLM a decision companion writes summaries with."""
        settings = self.get_agent_model_settings(agent_id)
        if settings["model_kind"] == "decision":
            return {"kind": "decision", "name": settings["decision_model"], "llm": settings["model"]}
        return {"kind": "llm", "name": settings["model"], "llm": None}

    async def _describe_all(self) -> dict[str, dict[str, Any]]:
        """Each agent's own description; one that is down is left out."""
        described: dict[str, dict[str, Any]] = {}
        for agent_id in self.list_agents():
            try:
                described[agent_id] = await self.get_client(agent_id).describe()
            except AgentUnavailableError:
                logger.warning("agent '%s' is unavailable; its tools are not listed", agent_id)
        return described

    async def describe_tools(self) -> list[dict[str, Any]]:
        seen: dict[str, dict[str, Any]] = {}
        agents_by_tool: dict[str, list[str]] = {}
        for agent_id, described in (await self._describe_all()).items():
            for tool in described.get("tools") or []:
                name = tool["name"]
                seen.setdefault(name, dict(tool))
                agents_by_tool.setdefault(name, []).append(agent_id)
        return [
            {"tool": tool, "agents": agents_by_tool[name]}
            for name, tool in seen.items()
        ]

    async def describe_skills(self) -> list[dict[str, Any]]:
        seen: dict[str, dict[str, Any]] = {}
        agents_by_skill: dict[str, list[str]] = {}
        for agent_id, described in (await self._describe_all()).items():
            for skill in described.get("skills") or []:
                name = skill["name"]
                seen.setdefault(name, dict(skill))
                agents_by_skill.setdefault(name, []).append(agent_id)
        return [
            {"skill": skill, "agents": agents_by_skill[name]}
            for name, skill in seen.items()
        ]

    async def aggregate_tool_invocations(
        self,
        from_ts: float | None = None,
        to_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        if self._shared_runtime_store is None:
            return []
        counts: dict[str, dict[str, Any]] = {}
        for agent_id in self.list_agents():
            rows = await self._shared_runtime_store.count_tool_invocations(
                agent_id, from_ts=from_ts, to_ts=to_ts
            )
            for row in rows:
                tool_name = row["tool_name"]
                n = row["count"]
                if tool_name not in counts:
                    counts[tool_name] = {"total": 0, "by_agent": {}}
                counts[tool_name]["total"] += n
                counts[tool_name]["by_agent"][agent_id] = n
        return [{"tool_name": name, **data} for name, data in counts.items()]

    async def aggregate_skill_invocations(
        self,
        from_ts: float | None = None,
        to_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        if self._shared_runtime_store is None:
            return []
        counts: dict[str, dict[str, Any]] = {}
        for agent_id in self.list_agents():
            rows = await self._shared_runtime_store.count_skill_invocations(
                agent_id, from_ts=from_ts, to_ts=to_ts
            )
            for row in rows:
                skill_name = row["skill_name"]
                n = row["count"]
                if skill_name not in counts:
                    counts[skill_name] = {"total": 0, "by_agent": {}}
                counts[skill_name]["total"] += n
                counts[skill_name]["by_agent"][agent_id] = n
        return [{"skill_name": name, **data} for name, data in counts.items()]

    async def close(self) -> None:
        if self._event_service is not None:
            await self._event_service.close()
            await self._event_service.store.close()
            self._event_service = None
        await self._workflow_service.close()
        for client in self._clients.values():
            await client.close()
        self._clients.clear()
        if self._agent_provider is not None:
            # Stops every agent process.
            await self._agent_provider.close()
        if self._sandboxes is not None:
            await self._sandboxes.close()
        if self._browsers is not None:
            await self._browsers.close()

        if self._shared_runtime_store is not None:
            await self._shared_runtime_store.close()
            self._shared_runtime_store = None
        if self._shared_memory_store is not None:
            await self._shared_memory_store.close()
            self._shared_memory_store = None
        if self._shared_workflow_store is not None:
            await self._shared_workflow_store.close()
            self._shared_workflow_store = None
        if self._policy_store is not None:
            await self._policy_store.close()
            self._policy_store = None

    def _ensure_workflow_task_agents(self, workflow: WorkflowSpec) -> None:
        # Agent steps bind an agent id (optionally with a spec to auto-register).
        # Code steps declare string-only dependencies through agent_ids.
        # Strategy-only workflows register their agents separately.
        bindings = [
            (step.agent_id, step.agent_spec)
            for step in workflow.steps
            if isinstance(step, AgentStep)
        ]
        for raw_agent_id, agent_spec in bindings:
            agent_id = str(raw_agent_id or "").strip()
            if not agent_id:
                raise ValueError("workflow step agent id is required")
            existing = self.get_registered_agent_spec(agent_id)
            if existing is None:
                if agent_spec is None:
                    raise ValueError(
                        f"workflow agent '{agent_id}' is not registered"
                    )
                self.register_workflow_agent(agent_spec, agent_id=agent_id)
            elif agent_spec is not None and existing is not agent_spec:
                raise ValueError(
                    f"workflow agent '{agent_id}' is already registered "
                    "with a different spec"
                )
        for step in workflow.steps:
            if not isinstance(step, CodeStep):
                continue
            for agent_id in step.agent_ids:
                if self.get_registered_agent_spec(agent_id) is None:
                    raise ValueError(
                        f"workflow agent '{agent_id}' declared by code step "
                        f"'{step.step_id}' is not registered"
                    )

    async def __aenter__(self) -> "Host":
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        del exc_type, exc, tb
        await self.close()


def _uses_default_memory_store(spec: AgentSpec) -> bool:
    return type(spec).build_memory_store is AgentSpec.build_memory_store


def resolve_host_id(explicit_value: str | None = None) -> str:
    """The host's id: the one given, the serving host's (``MASH_HOST_ID``), or new."""
    value = str(explicit_value or os.environ.get(MASH_HOST_ID_ENV) or "").strip()
    return value or uuid.uuid4().hex


__all__ = ["Host", "MASH_HOST_ID_ENV", "resolve_host_id"]
