"""Public types for loading a Mash host."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Union

from mash.runtime import Host, HostBuilder


HostFactory = Callable[[], Union[Host, HostBuilder]]


@dataclass(frozen=True)
class MashHostApp:
    """Host application entrypoint payload used by the host CLI loader."""

    factory: HostFactory
