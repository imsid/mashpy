"""The Pilot catalog: every agent the store ships, with its listing.

Each entry is an agent id and its spec factory; the spec's `build_metadata()`
is its store listing and what the companion routes by. Adding an agent to
the store is adding a package under `agents/` and one entry to `CATALOG`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from mash import AgentSpec

from .agents import builder, pilot


@dataclass(frozen=True)
class CatalogEntry:
    """One store listing: an agent id and its spec factory."""

    agent_id: str
    create_spec: Callable[[], AgentSpec]


CATALOG: tuple[CatalogEntry, ...] = (
    CatalogEntry(pilot.PILOT_AGENT_ID, pilot.PilotSpec),
    CatalogEntry(builder.BUILDER_AGENT_ID, builder.BuilderSpec),
)

__all__ = ["CATALOG", "CatalogEntry"]
