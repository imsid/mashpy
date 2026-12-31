"""The companion, which routes every host request: the default, and the base
class of an app's own.

An app replaces the default with a ``CompanionSpec`` subclass registered by
``HostBuilder.companion()``. It can override ``instructions()``,
``compaction_prompt()``, ``decide()``, and ``build_llm()``,
``build_agent_config()``, ``build_decider()`` and
``decision_board_messages()`` as on any spec. It has no tools.

With ``build_decider()``, the companion routes with a decision model and no
LLM call; its LLM still writes the board's summaries.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass

from mash.agents.masher.spec import _build_eval_llm, _select_eval_agent_provider_kind
from mash.core.config import AgentConfig
from mash.core.context import Message
from mash.core.llm import LLMProvider
from mash.core.llm.decisions import ChoiceAnswer, DecisionProvider, DecisionRequest, YesNoAnswer
from mash.core.llm.types import LLMRequest
from mash.memory.board import BOARD_COMPACTION_PROMPT
from mash.runtime.errors import retry_transient
from mash.runtime.host.directory import AgentMetadata
from mash.runtime.spec import AgentSpec
from mash.skills.registry import SkillRegistry
from mash.tools.registry import ToolRegistry

from .routing import COMPANION, FINAL_QUESTION, INSTRUCTIONS, ROUTE_QUESTION, output_schema

COMPANION_AGENT_ID = "companion"
BOARD_COMPACTION_TOKENS = 100_000
# Agent requests one message may take before the companion has to answer.
MAX_AGENT_RUNS = 8


class CompanionModelNotConfiguredError(RuntimeError):
    """No provider key is set, so the companion has no model to route with.

    Non-retryable: retrying makes the same call with the same missing key, so
    the request fails on the first call and the remedy is setting a key.
    """

    retryable = False
    error_code = "model_not_configured"

    def __init__(self) -> None:
        super().__init__(
            "the companion has no model: set GEMINI_API_KEY, OPENAI_API_KEY, "
            "ANTHROPIC_API_KEY or OSS_BASE_URL on the host"
        )


class _UnconfiguredLLM(LLMProvider):
    """The companion's model when no provider key is set.

    Every host has the companion, so it must start without a key; a host
    request then fails with this error instead of the whole host.
    """

    @property
    def model(self) -> str:
        return "unconfigured"

    async def send(self, request):
        raise CompanionModelNotConfiguredError()

    def set_event_logger(self, logger, agent_id: str) -> None:
        del logger, agent_id


def _routing_provider_options() -> dict:
    """Low thinking on Gemini: routing needs little, and each call is faster.

    ``COMPANION_AGENT_THINKING_LEVEL`` overrides the level; other providers
    get no options.
    """
    if _select_eval_agent_provider_kind() != "gemini":
        return {}
    level = os.getenv("COMPANION_AGENT_THINKING_LEVEL", "low").strip()
    return {"thinking_level": level} if level else {}


@dataclass(frozen=True)
class LoopStep:
    """An agent's part in the open request, once its request ended.

    ``entry`` is its board entry's number, ``task`` the part the companion
    gave it, ``text`` its reply, or the error when it ``failed``.
    """

    agent_id: str
    entry: int
    text: str
    task: str = ""
    failed: bool = False


@dataclass(frozen=True)
class DecideContext:
    """What ``CompanionSpec.decide`` decides from.

    ``board`` is the conversation's board as messages, ending with the new
    message as a user message; ``message`` is the new message's text.
    ``steps`` is what agents did for this message so far, oldest first: empty
    on the first decision. The board's last message shows them after the
    message's text.
    ``system_prompt`` is ``instructions()``, the output paragraph, the host's
    visible agents with the workflows under the manager, and the app's Cortex
    profile when it has one. ``route_request`` leaves the profile out. ``routes`` is
    the visible member agent ids, then ``companion``; only ``companion`` once
    ``max_agent_runs()`` agents have run for the message.

    With a decider, ``route_request`` is its request: the board's latest
    summary and last ``decision_board_messages()`` entries, then the new
    message, the ``route`` question over ``routes`` and the ``final`` question.
    ``companion_reply``
    is the reply when the decider picks ``companion``: the last agent's reply
    when one has run, else a fixed text that lists the agents.

    Each call through ``llm.send`` or ``decider.decide`` is recorded as its
    own step, with the kind, provider and model of the call and its usage.
    """

    message: str
    board: list[Message]
    system_prompt: str
    routes: list[str]
    llm: LLMProvider
    config: AgentConfig
    decider: DecisionProvider | None = None
    route_request: DecisionRequest | None = None
    companion_reply: str = ""
    steps: tuple[LoopStep, ...] = ()


@dataclass(frozen=True)
class Route:
    """Hand the message to ``agent_id``, one of ``DecideContext.routes``.

    When ``final``, the agent's reply is the reply to the user. When not, its
    result comes back: the companion decides again, with it in
    ``DecideContext.steps``. ``task`` is the agent's part of the message, shown
    to it after the user's message; it is dropped when the agent has the whole
    message (a final first decision). A message that asks for structured output
    goes to one agent, so its route is always final.

    ``probabilities`` is each route's, when a decision model chose; it is
    recorded with the decision. The runtime records each model call
    ``decide`` makes through ``ctx.llm`` or ``ctx.decider``, with its usage.
    """

    agent_id: str
    probabilities: dict[str, float] | None = None
    task: str = ""
    final: bool = True


@dataclass(frozen=True)
class Answer:
    """Answer the message with ``text``; ``probabilities`` as on ``Route``."""

    text: str
    probabilities: dict[str, float] | None = None


class CompanionSpec(AgentSpec):
    """Routes or answers each host request; it runs no agent loop and has no
    tools.

    ``decide`` makes the choice: by default one structured output call. The
    runtime builds the call's system prompt per host from
    ``instructions()`` and the members' metadata, records the decision, and
    hands off or writes the answer. The same model writes a conversation's
    board summary with ``compaction_prompt()``.
    """

    def get_agent_id(self) -> str:
        return COMPANION_AGENT_ID

    def build_metadata(self) -> AgentMetadata:
        return AgentMetadata(
            display_name="Companion",
            description=(
                "Built-in router: hands each user message to the agent that "
                "handles it, or answers it itself."
            ),
            capabilities=["routing", "answers from the conversation", "board summaries"],
            usage_guidance=(
                "Every request to a host goes to it. Hosts do not list it among "
                "their agents."
            ),
        )

    def instructions(self) -> str:
        """How the companion decides: the first part of its system prompt.

        The runtime adds the output paragraph, the host's agents and the app's
        Cortex profile after it.
        """
        return INSTRUCTIONS

    def compaction_prompt(self) -> str:
        """The system prompt of a conversation's board summary."""
        return BOARD_COMPACTION_PROMPT

    def max_agent_runs(self) -> int:
        """Agent requests one message may take; then the companion answers."""
        return MAX_AGENT_RUNS

    async def decide(self, ctx: DecideContext) -> Route | Answer:
        """Route the message or answer it.

        A message that needs several agents gets a route that isn't final, and
        this decides again with that agent's result in ``ctx.steps``.

        With a decider, one decision call: the most probable route wins, and
        ``companion`` answers with ``ctx.companion_reply``. Otherwise one
        structured output call to the LLM.
        """
        if ctx.decider is not None and ctx.route_request is not None:
            response = await retry_transient(lambda: ctx.decider.decide(ctx.route_request))
            answer = response.answers.get(ROUTE_QUESTION)
            if not isinstance(answer, ChoiceAnswer):
                raise RuntimeError("the companion's decision has no route")
            if answer.choice == COMPANION:
                return Answer(ctx.companion_reply, probabilities=answer.probabilities)
            final = response.answers.get(FINAL_QUESTION)
            return Route(
                answer.choice,
                probabilities=answer.probabilities,
                final=not isinstance(final, YesNoAnswer) or final.probability >= 0.5,
            )
        request = LLMRequest(
            model=ctx.llm.model,
            system=ctx.system_prompt,
            messages=[message.to_llm_message() for message in ctx.board],
            tools=[],
            max_tokens=ctx.config.max_tokens,
            temperature=0.0,
            provider_options={
                **ctx.config.provider_options,
                "structured_output": output_schema(ctx.routes),
            },
        )
        response = await retry_transient(lambda: ctx.llm.send(request))
        if response.stop_reason in {"max_tokens", "refusal", "error"}:
            raise RuntimeError(f"the companion's call stopped: {response.stop_reason}")
        try:
            output = json.loads(response.text)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"the companion's call returned invalid JSON: {exc.msg}") from exc
        if not isinstance(output, dict):
            raise RuntimeError("the companion's call must return a JSON object")
        route = str(output.get("route") or "")
        if route == COMPANION:
            return Answer(str(output.get("answer") or ""))
        return Route(
            route, task=str(output.get("task") or ""), final=output.get("final") is not False
        )

    def build_tools(self) -> ToolRegistry:
        return ToolRegistry()

    def build_skills(self) -> SkillRegistry:
        return SkillRegistry()

    def build_llm(self) -> LLMProvider:
        # The same provider selection as masher's built-in agents, with
        # COMPANION_AGENT_<PROVIDER>_MODEL overrides.
        if _select_eval_agent_provider_kind() is None:
            return _UnconfiguredLLM()
        return _build_eval_llm(
            agent_id=COMPANION_AGENT_ID, prefix="COMPANION_AGENT", label="companion agent"
        )

    def build_agent_config(self) -> AgentConfig:
        return AgentConfig(
            agent_id=COMPANION_AGENT_ID,
            system_prompt=self.instructions(),
            # The board's threshold: the companion summarizes a conversation's
            # board once its entries since the last summary reach this many
            # tokens. The board is in every model call of every request in the
            # conversation, so it sits well below the per-request default.
            compaction_token_threshold=BOARD_COMPACTION_TOKENS,
            provider_options=_routing_provider_options(),
        )

    def enable_runtime_tools(self) -> bool:
        return False

    def enable_sandbox(self) -> bool:
        return False


__all__ = [
    "COMPANION_AGENT_ID",
    "Answer",
    "CompanionSpec",
    "DecideContext",
    "LoopStep",
    "Route",
]
