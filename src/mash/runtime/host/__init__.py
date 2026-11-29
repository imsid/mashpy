"""Host exports.

Lazy exports: submodules here import back into ``mash.runtime.service`` and
``mash.runtime.factory``, which themselves import ``host.directory``. Keeping
this package init lazy breaks the cycle.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .builder import HostBuilder
    from .host import AgentDisabledError, AgentInUseError, Host
    from .directory import AgentMetadata

__all__ = [
    "AgentDisabledError",
    "AgentInUseError",
    "AgentMetadata",
    "Host",
    "HostBuilder",
]

_EXPORTS: dict[str, tuple[str, str]] = {
    "AgentDisabledError": (".host", "AgentDisabledError"),
    "AgentInUseError": (".host", "AgentInUseError"),
    "AgentMetadata": (".directory", "AgentMetadata"),
    "Host": (".host", "Host"),
    "HostBuilder": (".builder", "HostBuilder"),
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
