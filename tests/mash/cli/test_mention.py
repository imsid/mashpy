"""``@agent message``: the agent a message names, checked against the host's."""

from __future__ import annotations

import pytest

from mash.cli.mention import host_agents, split_mention, typed_message

AGENTS = ["builder", "pilot"]


def test_a_message_that_starts_with_at_names_that_agent() -> None:
    assert split_mention("@pilot fly it", AGENTS) == ("pilot", "fly it")
    assert split_mention("@pilot\n  fly it\nnow", AGENTS) == ("pilot", "fly it\nnow")


def test_a_message_without_a_leading_at_names_none() -> None:
    assert split_mention("ask @pilot", AGENTS) == (None, "ask @pilot")


def test_an_unknown_name_is_refused_with_the_names_there_are() -> None:
    with pytest.raises(ValueError, match="'@nobody' is not one of the host's agents: @builder, @pilot"):
        split_mention("@nobody fly", AGENTS)
    with pytest.raises(ValueError, match="'@' is not"):
        split_mention("@ fly", AGENTS)


def test_a_name_with_no_message_is_refused() -> None:
    with pytest.raises(ValueError, match="add a message after @pilot"):
        split_mention("@pilot   ", AGENTS)


def test_the_hosts_agents_come_with_their_display_names() -> None:
    host = {"agents": [
        {"agent_id": "pilot", "metadata": {"display_name": "Pilot"}},
        {"agent_id": "bare", "metadata": None},
    ]}
    assert host_agents(host) == [("pilot", "Pilot"), ("bare", "")]


def test_an_event_shows_as_typed() -> None:
    assert typed_message({"message": "fly it", "agent_id": "pilot"}) == "@pilot fly it"
    assert typed_message({"message": "fly it", "agent_id": None}) == "fly it"
