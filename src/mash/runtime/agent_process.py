"""Serving one agent of a host in its own process.

The host runs ``mash agent serve`` as a child process per agent. It builds the
same host the serving process runs, under the serving host's id
(``MASH_HOST_ID``), serves one agent from it behind an
``AgentServer`` on a localhost port, and reaches the host for everything else: the companion's routed requests and workflow runs go to the host's H2A relay
(``{host}/h2a``) with the agent's token, and the host checks them against the
host's members, the same list this process builds.
When the host has sandboxes, every agent served here gets ``run_code``,
``sandbox_put`` and ``sandbox_get``, which act in the request policy's sandbox
through the host's ``/sandbox`` relay, unless its spec's ``enable_sandbox()``
returns False. When the host has browsers, an agent whose spec lists sites
(``browser_sites()``) also gets the browser tools, which act in the request
policy's browser through the host's ``/browser`` relay. When
the host enables Cortex, it also gets read access to the request app's Cortex.
The host itself is never started in an agent process; it only supplies the
agent's spec, its members and their metadata.
"""

from __future__ import annotations

import os
import signal
import threading
import time
import uuid
from typing import Any

from .client import AgentClient, WorkflowRelayClient
from .host.directory import AgentMetadata
from .server import AgentServer

MASH_AGENT_TOKEN_ENV = "MASH_AGENT_TOKEN"
MASH_HOST_API_URL_ENV = "MASH_HOST_API_URL"
# Set to "1" by the host when it has sandboxes, so agents get the sandbox tools.
MASH_SANDBOX_ENABLED_ENV = "MASH_SANDBOX_ENABLED"
# Set to "1" by the host when it has browsers, so agents with sites get the
# browser tools.
MASH_BROWSER_ENABLED_ENV = "MASH_BROWSER_ENABLED"
# The host's pid: an agent process stops when its host is gone.
MASH_PARENT_PID_ENV = "MASH_PARENT_PID"


class HostRelay:
    """Host access for an agent process: the host's agents resolve to the relay."""

    def __init__(self, host: Any, *, host_api_url: str, token: str) -> None:
        self._host = host
        self._relay_url = f"{host_api_url.rstrip('/')}/h2a"
        self._token = token
        self._clients: dict[str, AgentClient] = {}
        self._workflow_client: WorkflowRelayClient | None = None

    def members(self) -> dict[str, Any]:
        """The host's member agents and workflows, which the companion routes among."""
        return self._host.members()

    def get_agent_metadata(self, agent_id: str) -> AgentMetadata | None:
        return self._host.get_agent_metadata(agent_id)

    def get_workflow(self, workflow_id: str) -> Any:
        """The workflow's spec, as the host registered it, or None."""
        try:
            return self._host.get_workflow_registry().get(workflow_id)
        except KeyError:
            return None

    def get_workflow_client(self) -> WorkflowRelayClient:
        if self._workflow_client is None:
            self._workflow_client = WorkflowRelayClient(self._relay_url, token=self._token)
        return self._workflow_client

    def get_client(self, agent_id: str) -> AgentClient:
        client = self._clients.get(agent_id)
        if client is None:
            client = AgentClient(self._relay_url, agent_id, token=self._token)
            self._clients[agent_id] = client
        return client


def build_agent_server(
    host: Any,
    agent_id: str,
    *,
    token: str,
    host_api_url: str,
    runtime_database_url: str | None = None,
    sandbox_tools: bool = False,
    browser_tools: bool = False,
) -> AgentServer:
    """Build the ``AgentServer`` for one agent of ``host``."""
    resolved_agent_id = str(agent_id or "").strip()
    spec = host.get_registered_agent_spec(resolved_agent_id)
    if spec is None:
        raise ValueError(f"agent '{resolved_agent_id}' is not registered on the host")
    if not str(token or "").strip():
        raise ValueError("agent token is required")
    if not str(host_api_url or "").strip():
        raise ValueError("host API URL is required")

    server = AgentServer.from_spec(
        spec,
        runtime_database_url=runtime_database_url,
        session_id=str(uuid.uuid4()),
        token=token,
    )
    server.runtime.attach_host_access(
        HostRelay(host, host_api_url=host_api_url, token=token)
    )
    if sandbox_tools and spec.enable_sandbox():
        server.runtime.enable_sandbox_tools(host_api_url=host_api_url, token=token)
    if browser_tools and spec.browser_sites():
        server.runtime.enable_browser_tools(host_api_url=host_api_url, token=token)
    if host.cortex is not None:
        from mash.agents.cortex import CortexReader, CortexStore
        from mash.core.database import resolve_database_url

        database_url = runtime_database_url or resolve_database_url()
        server.runtime.enable_cortex(CortexReader(CortexStore(database_url), host.cortex))
    return server


def resolve_agent_token(explicit_value: str | None = None) -> str | None:
    value = str(explicit_value or os.environ.get(MASH_AGENT_TOKEN_ENV) or "").strip()
    return value or None


def resolve_host_api_url(explicit_value: str | None = None) -> str | None:
    value = str(explicit_value or os.environ.get(MASH_HOST_API_URL_ENV) or "").strip()
    return value or None


def resolve_sandbox_enabled() -> bool:
    return os.environ.get(MASH_SANDBOX_ENABLED_ENV, "").strip() == "1"


def resolve_browser_enabled() -> bool:
    return os.environ.get(MASH_BROWSER_ENABLED_ENV, "").strip() == "1"


def stop_with_parent() -> None:
    """Shut this process down when the host that started it exits.

    The host stops its children on a clean shutdown; this covers a host that
    was killed, so no agent outlives it and recovers requests twice.
    """
    value = os.environ.get(MASH_PARENT_PID_ENV, "").strip()
    if not value:
        return
    parent = int(value)

    def _watch() -> None:
        while os.getppid() == parent:
            time.sleep(1.0)
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=_watch, name="mash-parent-watch", daemon=True).start()


__all__ = [
    "MASH_AGENT_TOKEN_ENV",
    "MASH_HOST_API_URL_ENV",
    "MASH_PARENT_PID_ENV",
    "MASH_BROWSER_ENABLED_ENV",
    "MASH_SANDBOX_ENABLED_ENV",
    "HostRelay",
    "build_agent_server",
    "resolve_agent_token",
    "resolve_host_api_url",
    "resolve_browser_enabled",
    "resolve_sandbox_enabled",
    "stop_with_parent",
]
