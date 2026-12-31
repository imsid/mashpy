"""The companion: the router of every host request, to the host's agents."""

from .spec import (
    COMPANION_AGENT_ID,
    Answer,
    CompanionSpec,
    DecideContext,
    LoopStep,
    Route,
)

__all__ = ["COMPANION_AGENT_ID", "Answer", "CompanionSpec", "DecideContext", "LoopStep", "Route"]
