"""Pilot host assembly: the catalog's agents, the changelog workflow and evals.

Spec classes live in their catalog sub-packages; this module wires them into
one host. The mashpy checkout the agents read is mounted at ``REPO_ROOT`` by
the deployment (docker-compose.pilot.yml).
"""

from __future__ import annotations

from mash import Host, HostBuilder

from .catalog import CATALOG
from .catalog.workflows.changelog import build_changelog_workflow_spec


def build_host() -> Host:
    """Build the Pilot host: pilot, builder, the changelog workflow, and evals.

    The companion routes each message among pilot, builder and the workflows.
    """
    builder = HostBuilder().enable_evals()
    for entry in CATALOG:
        builder.agent(entry.create_spec(), metadata=entry.build_metadata())
    builder.workflow(build_changelog_workflow_spec())
    return builder.build()
