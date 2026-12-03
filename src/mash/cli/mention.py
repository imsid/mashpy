"""``@agent message``: send one message to a named agent of the host.

A message that starts with ``@`` names the agent the companion routes it to,
without classifying it. The name must be one of the host's agents; the CLI
checks it before posting, so an unknown name never reaches the host.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

_MENTION = re.compile(r"@(\S*)\s*")


def host_agents(host: dict[str, Any]) -> list[tuple[str, str]]:
    """``(agent_id, display name)`` of each of the host's agents, from ``GET /host``."""
    agents: list[tuple[str, str]] = []
    for member in host.get("agents") or []:
        if not isinstance(member, dict) or not member.get("agent_id"):
            continue
        metadata = member.get("metadata") or {}
        agents.append((str(member["agent_id"]), str(metadata.get("display_name") or "")))
    return agents


def split_mention(message: str, agent_ids: Sequence[str]) -> tuple[str | None, str]:
    """The agent a message names and the message without it.

    A message that does not start with ``@`` names no agent. Raises
    ``ValueError`` for a name that is not one of ``agent_ids``, or for a name
    with no message after it.
    """
    if not message.startswith("@"):
        return None, message
    match = _MENTION.match(message)
    assert match is not None
    name = match.group(1)
    if name not in agent_ids:
        known = ", ".join(f"@{agent_id}" for agent_id in agent_ids)
        raise ValueError(
            f"'@{name}' is not one of the host's agents: {known}"
            if known
            else "the host has no agents"
        )
    text = message[match.end():].strip()
    if not text:
        raise ValueError(f"add a message after @{name}")
    return name, text


def typed_message(record: dict[str, Any]) -> str:
    """An event's message as it was typed: ``@agent`` first when it named one."""
    message = str(record.get("message") or "")
    agent_id = record.get("agent_id")
    return f"@{agent_id} {message}" if agent_id else message


__all__ = ["host_agents", "split_mention", "typed_message"]
