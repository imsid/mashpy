"""What the companion asks its model: the system prompt and the output schema.

The companion makes one structured output call per message. Its input is the
system prompt (the companion's instructions, the output paragraph, then the
host's agents, the workflow manager with the workflows it runs), the app's
Cortex profile when it has one (``APP MEMORY``, added by the runtime), then the
conversation's board as messages, then the new message. The host's members
don't change while the host runs and the profile changes only with a Cortex
build, so an app's requests share the system prompt as a cached prefix; the
board only grows between summaries.

The output is ``{"route", "task", "final", "answer"}``: ``route`` is one of the
host's visible member agent ids or ``companion``; ``final`` is false when the
agent's result comes back for another decision, and ``task`` is its part of the
message then; ``answer`` is the companion's reply when it answers the message
itself. The output paragraph belongs to the runtime,
so instructions an app writes can't contradict the schema.

A companion with a decider asks its decision model two questions instead: a
choice over the same routes (``route_question``), each described by the
agent's block from the system prompt, and whether the route is final
(``final_question``). It writes no task. When ``companion`` wins, the reply is
``companion_reply``, written from the agents' metadata with no model call.
"""

from __future__ import annotations

from typing import Any, Iterable, Optional

from mash.core.llm.decisions import Choice, YesNo
from mash.runtime.host.directory import AgentMetadata

# The route of a message the companion answers itself: its own agent id.
COMPANION = "companion"

INSTRUCTIONS = """You are the companion. You read each message the user sends in a conversation
with this host's agents first, and either hand it to the agent that handles
it, or to several in turn, or answer it yourself.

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
   says what it works from and what it leaves to others. When one agent can do
   all of it, that agent gets all of it.
3. A message to do something now that no one agent can do alone goes to the
   agents that can, one at a time. Start with the one whose result the others
   need.
4. A message to run one of the workflows, to set up work that repeats or
   watches for something, or about this conversation's workflow runs and
   schedules goes to workflow-manager. Work to do once, now, is not a workflow,
   however many agents it takes.
5. Otherwise it goes to companion, which is you: answer it yourself.
   Greetings, questions about what the agents and workflows can do, questions
   the conversation or APP MEMORY already answers. When two
   agents fit equally well and the conversation doesn't settle it, ask the
   user which one, naming the two.

When the last message has "Steps so far", agents have already worked on it.
Decide what is left of what the user asked for:
- Something is left: hand it to the agent that does it.
- Nothing is left, or a step failed or found nothing for the next agent to
  work with: answer the user yourself, from the steps.
Don't add work the user didn't ask for, and don't repeat a step that is done.

You have no tools: you know only this prompt and the conversation. When the
prompt has an APP MEMORY section, it is what you remember from the user's
earlier conversations: use it when they ask what you know about them. Answer
only from what the prompt and the conversation say. When they don't say it
and no agent or workflow fits, say you don't know and what the agents and workflows can help with.
Don't make an answer up, and don't send a message to an agent that doesn't
fit it.
"""

OUTPUT_INSTRUCTIONS = """Output:
- route: the agent's id, or "companion" to answer yourself.
- final: whether this finishes the message. true when no other agent has to
  work after this one: its reply goes to the user as the answer. Most messages
  need one agent, so their route is final. false when another agent has to
  work on its result: the result comes back to you, and you decide again.
  Always true for "companion".
- task: when several agents work on the message, this agent's part of it, in
  one sentence that keeps to what the user asked. "" when it has the whole
  message, and for "companion".
- answer: your reply to the user when route is "companion", and "" otherwise.
  Write it as you would say it to the user; don't mention routes, steps or
  entries.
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


def agent_block(
    agent_id: str,
    meta: Optional[AgentMetadata],
    workflows: list[Any],
    *,
    manager_id: str,
) -> list[str]:
    """One agent's lines in the system prompt: its metadata with its
    examples, and the workflows under the manager."""
    if meta is None:
        lines = [f"- {agent_id}"]
    else:
        lines = [f"- {agent_id} | {meta.display_name}: {meta.description}"]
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
    return lines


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
        lines += agent_block(agent_id, meta, workflows, manager_id=manager_id)
    return "\n".join(lines)


def route_choices(agent_ids: Iterable[str]) -> list[str]:
    """The route enum: the host's visible member agent ids and ``companion``."""
    return list(dict.fromkeys([*agent_ids, COMPANION]))


ROUTE_QUESTION = "route"
FINAL_QUESTION = "final"

COMPANION_OPTION = (
    "The companion answers the message itself: greetings, questions about what "
    "the agents and workflows can do, and messages no agent fits."
)


def route_question(
    instructions: str,
    agents: list[tuple[str, Optional[AgentMetadata]]],
    workflows: list[Any],
    *,
    manager_id: str,
) -> Choice:
    """The decision model's question: which visible agent, or ``companion``.

    Each option is an agent's block from the system prompt, without its
    leading "- ".
    """
    options: dict[str, str] = {}
    for agent_id, meta in visible(agents):
        block = agent_block(agent_id, meta, workflows, manager_id=manager_id)
        block[0] = block[0][2:]
        options[agent_id] = "\n".join(block)
    options[COMPANION] = COMPANION_OPTION
    return Choice(instructions.rstrip(), options)


def final_question(agents: list[tuple[str, Optional[AgentMetadata]]]) -> YesNo:
    """The decision model's second question: whether one agent finishes the message.

    It lists the visible agents, since the answer depends on what each can do.
    """
    lines = [
        "One of these agents, on its own, can do everything that is left to do for the "
        "user's last message, with only the data it works from.",
        "",
        "AGENTS",
    ]
    for agent_id, meta in visible(agents):
        if meta is None:
            lines.append(f"- {agent_id}")
            continue
        lines.append(f"- {agent_id}: {meta.description} {meta.usage_guidance or ''}".rstrip())
    return YesNo(
        "\n".join(lines),
        yes="One agent covers all of it. Setting up work that repeats or watches for "
        "something is one agent's job, whatever that work involves.",
        no="It takes two agents: one has to find something that another one then uses.",
    )


def companion_reply(agents: list[tuple[str, Optional[AgentMetadata]]]) -> str:
    """The companion's reply when its decision model picks ``companion``: the
    visible agents and how to name one."""
    shown = visible(agents)
    lines = ["I'm not sure which agent this is for. You can ask:"]
    for agent_id, meta in shown:
        lines.append(f"- {agent_id}: {meta.description}" if meta is not None else f"- {agent_id}")
    if shown:
        lines.append(f"Or name one with @, like @{shown[0][0]}.")
    return "\n".join(lines)


def output_schema(choices: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "route": {"type": "string", "enum": list(choices)},
            "task": {"type": "string"},
            "final": {"type": "boolean"},
            "answer": {"type": "string"},
        },
        "required": ["route", "task", "final", "answer"],
        "additionalProperties": False,
    }


__all__ = [
    "COMPANION",
    "COMPANION_OPTION",
    "FINAL_QUESTION",
    "INSTRUCTIONS",
    "OUTPUT_INSTRUCTIONS",
    "ROUTE_QUESTION",
    "agent_block",
    "companion_reply",
    "final_question",
    "output_schema",
    "route_choices",
    "route_question",
    "system_prompt",
    "visible",
]
