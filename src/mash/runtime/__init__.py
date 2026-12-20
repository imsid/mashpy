"""Mash runtime package."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .client import AgentClient, AgentClientError, AgentClientLike
    from .host import Host, HostBuilder
    from .host.directory import AgentMetadata
    from .server import AgentServer
    from .service import AgentRuntime
    from .spec import AgentSpec, DecisionAgentSpec

__all__ = [
    "AgentSpec",
    "DecisionAgentSpec",
    "AgentRuntime",
    "AgentServer",
    "AgentClient",
    "AgentClientError",
    "AgentClientLike",
    "Host",
    "HostBuilder",
    "AgentMetadata",
]

_EXPORTS: dict[str, tuple[str, str]] = {
    "AgentSpec": (".spec", "AgentSpec"),
    "DecisionAgentSpec": (".spec", "DecisionAgentSpec"),
    "AgentRuntime": (".service", "AgentRuntime"),
    "AgentServer": (".server", "AgentServer"),
    "AgentClient": (".client", "AgentClient"),
    "AgentClientError": (".client", "AgentClientError"),
    "AgentClientLike": (".client", "AgentClientLike"),
    "Host": (".host", "Host"),
    "HostBuilder": (".host", "HostBuilder"),
    "AgentMetadata": (".host.directory", "AgentMetadata"),
}


def __getattr__(name: str) -> Any:
    try:
        module_name, attr_name = _EXPORTS[name]
    except KeyError as exc:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc
    module = import_module(module_name, __name__)
    value = getattr(module, attr_name)
    globals()[name] = value
    return value
