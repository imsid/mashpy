"""What the companion asks its model: the system prompt and the output schema.

The companion makes one structured output call per message. Its input is the
system prompt (the companion's instructions, the output paragraph, then the
host's agents, the workflow manager with the workflows it runs), then the
conversation's board as messages, then the new message. The system prompt is
built from the host's members, which don't change while the host runs, so
every request on the host shares it as a cached prefix; the board only grows
between summaries.

The output is ``{"route", "answer"}``: ``route`` is one of the host's visible
member agent ids or ``answer``, and ``answer`` is the companion's reply when
it answers the message itself. The output paragraph belongs to the runtime,
so instructions an app writes can't contradict the schema.
"""

from __future__ import annotations

from typing import Any, Iterable, Optional

from mash.runtime.host.directory import AgentMetadata

ANSWER = "answer"

INSTRUCTIONS = """You are the companion. You read each message the user sends in a conversation
with this host's agents first, and either hand it to the one agent that
handles it or answer it yourself.

Your history is the conversation so far. Each earlier message is labelled
with its entry number and the agent that answered it, such as
"[entry 4 · inbox]". The last message is the one to handle now.

Decide in this order:
1. A message that continues an exchange in the conversation goes to the agent
   that answered that exchange: it answers a question the agent asked,
   follows up on the agent's reply, or refers to something from it ("it",
   "that one", "the artifact").
2. A message that is a job for one of the agents below goes to that agent.
   Judge by what the agent can do and the data it works from; its guidance
   says what it works from and what it leaves to others.
3. A message to run one of the workflows, to set up work that repeats or
   watches for something, for a multi-step job no single agent does, or about
   this conversation's workflow runs and schedules goes to workflow-manager.
4. Otherwise answer it yourself: greetings, questions about what the agents
   and workflows can do, questions the conversation already answers. When two
   agents fit equally well and the conversation doesn't settle it, ask the
   user which one, naming the two.

You have no tools: you know only this prompt and the conversation. Answer
only from what they say. When they don't say it and no agent or workflow
fits, say you don't know and what the agents and workflows can help with.
Don't make an answer up, and don't send a message to an agent that doesn't
fit it.
"""

OUTPUT_INSTRUCTIONS = """Output: route is the agent's id, or "answer" to answer yourself. answer is
your reply to the user when route is "answer", and "" otherwise. Write the
reply as you would say it to the user; don't mention routes or entries.
"""


def _workflow_lines(workflows: list[Any]) -> list[str]:
    lines: list[str] = []
    for workflow in workflows:
        metadata = workflow.metadata if isinstance(getattr(workflow, "metadata", None), dict) else {}
        name = str(metadata.get("display_name") or workflow.workflow_id).strip()
        description = str(metadata.get("description") or "").strip()
        head = f"  - {workflow.workflow_id} | {name}"
        lines.append(f"{head}: {description}" if description else head)
    return lines


def visible(agents: list[tuple[str, Optional[AgentMetadata]]]) -> list[tuple[str, Optional[AgentMetadata]]]:
    """The agents the companion lists and can pick: those not marked hidden."""
    return [(a, meta) for a, meta in agents if meta is None or meta.companion_visible]


def system_prompt(
    instructions: str,
    agents: list[tuple[str, Optional[AgentMetadata]]],
    workflows: list[Any],
    *,
    manager_id: str,
) -> str:
    """The instructions, the output paragraph, then each visible member agent
    with its examples; the workflows go under the manager."""
    lines = [instructions.rstrip(), "", OUTPUT_INSTRUCTIONS.rstrip(), "", "AGENTS"]
    for agent_id, meta in visible(agents):
        if meta is None:
            lines.append(f"- {agent_id}")
        else:
            lines.append(f"- {agent_id} | {meta.display_name}: {meta.description}")
            if meta.capabilities:
                lines.append(f"  Capabilities: {', '.join(meta.capabilities)}")
            if meta.usage_guidance:
                lines.append(f"  Guidance: {meta.usage_guidance}")
            if meta.examples:
                lines.append("  Examples:")
                lines += [f"    - {example}" for example in meta.examples]
        if agent_id == manager_id:
            lines.append("  Workflows it runs:")
            lines += _workflow_lines(workflows) or ["  (none registered)"]
    return "\n".join(lines)


def route_choices(agent_ids: Iterable[str]) -> list[str]:
    """The route enum: the host's visible member agent ids and ``answer``."""
    return list(dict.fromkeys([*agent_ids, ANSWER]))


def output_schema(choices: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "route": {"type": "string", "enum": list(choices)},
            "answer": {"type": "string"},
        },
        "required": ["route", "answer"],
        "additionalProperties": False,
    }


__all__ = [
    "ANSWER",
    "INSTRUCTIONS",
    "OUTPUT_INSTRUCTIONS",
    "output_schema",
    "route_choices",
    "system_prompt",
    "visible",
]
