"""A host for ``mash agent serve`` children spawned by the process tests.

The agent ids (comma-separated) and the model's delay come from the
environment, so each test gets agents of its own in the shared database.
``TEST_PROCESS_READY_FILE`` names a file the host cannot be built without.
``TEST_PROCESS_COMPANION`` set registers ``AppCompanion`` as the host's
companion.
"""

from __future__ import annotations

import os

from mash import HostBuilder
from mash.agents.companion import Answer, CompanionSpec, DecideContext, Route
from mash.testing.runtime_fixtures import build_spec

APP_COMPANION_ANSWER = "answered by the app's companion"


class AppCompanion(CompanionSpec):
    """Answers every message with a fixed reply and no model call."""

    async def decide(self, ctx: DecideContext) -> Route | Answer:
        return Answer(APP_COMPANION_ANSWER)


def build_host():
    ready_file = os.environ.get("TEST_PROCESS_READY_FILE")
    if ready_file and not os.path.exists(ready_file):
        raise RuntimeError("not ready to start")
    builder = HostBuilder()
    for agent_id in os.environ["TEST_PROCESS_AGENT_ID"].split(","):
        builder.agent(
            build_spec(
                agent_id=agent_id,
                response_text="process-ok",
                delay_seconds=float(os.environ.get("TEST_PROCESS_DELAY", "0")),
            ),
        )
    if os.environ.get("TEST_PROCESS_COMPANION"):
        builder.companion(AppCompanion())
    return builder.build()
