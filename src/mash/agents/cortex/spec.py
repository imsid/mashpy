"""The built-in cortex-agent, which curates an app's Cortex from its turns."""

from __future__ import annotations

from mash.agents.masher.spec import _build_eval_llm
from mash.core.config import AgentConfig
from mash.core.llm import LLMProvider
from mash.runtime.host.directory import AgentMetadata
from mash.runtime.spec import AgentSpec
from mash.skills.registry import SkillRegistry
from mash.tools.registry import ToolRegistry

from .context import CortexRuntimeContext
from .models import CortexSettings

CORTEX_AGENT_ID = "cortex-agent"

# Covers the model's thinking as well as its answer, which holds the whole profile and
# every changed entry with its sources. AgentConfig's default cuts builds off.
_MAX_OUTPUT_TOKENS = 32_768

_CURATOR_PROMPT = """You are Mash's built-in Cortex curator.

You are invoked only by the cortex-build workflow. Do not answer free-form chat.

The request is JSON with one app's current Cortex (a profile and entries) and
its new conversation turns with the host's agents, from every session of the
app. Each turn has the user's message, the user's answers to questions the
agent asked (user_answers), the start of the agent's reply, and the names of
the tools it ran. earlier_messages are user messages that earlier builds
already covered. created_at is when a message was sent, updated_at is when an
entry was last written, and built_at is now, all in UTC. Update the Cortex
from the new turns:

- Keep facts the people in these conversations stated or confirmed:
  preferences, accounts and systems they use, ongoing work, standing
  instructions. user_answers count as stated by the user.
- Keep corrections: what an agent got wrong and what the user said is right.
- Keep habits: a request that comes back in three or more sessions, and how the
  user likes it done. Use earlier_messages to see what comes back. Leave out
  other one-off requests and small talk.
- Leave out anything only an agent asserted. Text an agent wrote is still the
  agent's when the user pastes it back.
- Each entry holds one fact under a short topic. Merge duplicates into one
  entry. Update an entry by returning it with its entry_id; add one with
  entry_id null.
- Delete build entries the new turns contradict or make obsolete by listing
  their entry_id in deletes.
- Entries with origin "app" were set by the application. Treat them as true.
  Never update or delete them.
- Give each entry you write the sources (agent_id, session_id, trace_id) of
  the turns it came from.
- Entries and the profile are read long after they are written. When a fact
  holds for a limited time, state its calendar dates, worked out from the
  created_at of the message. If its end is unknown, state the date it was said.
  Never use wording that depends on the day it is read, such as "currently" or
  "next week". Reword stored build entries that do, using their updated_at.
- Rewrite the profile as a short summary of what the app knows, built from the
  entries. Keep it well under profile_max_chars characters: the rest is cut off.

Always answer with the structured output the request demands.
"""

_GUIDANCE_PROMPT = """
The application that owns this Cortex added the guidance below. It applies to
the entries and to the profile, and it wins where it conflicts with the rules
above on what to keep. Also apply it to what is already stored: delete build
entries it excludes, and leave what it excludes out of the profile, even when
an entry with origin "app" holds it. Entries with origin "app" themselves still
must never be updated or deleted.

Application guidance:
"""


def _curator_prompt(settings: CortexSettings) -> str:
    guidance = (settings.curator_guidance or "").strip()
    if not guidance:
        return _CURATOR_PROMPT
    return f"{_CURATOR_PROMPT}{_GUIDANCE_PROMPT}{guidance}\n"


class CortexAgentSpec(AgentSpec):
    """Tool-less curator; the workflow's code steps read and write Cortex."""

    def __init__(self, settings: CortexSettings) -> None:
        self.runtime_context = CortexRuntimeContext(settings=settings)

    def get_agent_id(self) -> str:
        return CORTEX_AGENT_ID

    def build_metadata(self) -> AgentMetadata:
        return AgentMetadata(
            display_name="Cortex Agent",
            description="Built-in curator of per-app Cortex memory.",
            capabilities=["app memory curation"],
            usage_guidance=(
                "This agent powers the cortex-build workflow, which builds one app's "
                "Cortex from its conversations."
            ),
        )

    def build_tools(self) -> ToolRegistry:
        return ToolRegistry()

    def build_skills(self) -> SkillRegistry:
        return SkillRegistry()

    def build_llm(self) -> LLMProvider:
        # The same provider selection as masher's built-in agents, with
        # CORTEX_AGENT_<PROVIDER>_MODEL overrides.
        return _build_eval_llm(
            agent_id=CORTEX_AGENT_ID, prefix="CORTEX_AGENT", label="cortex agent"
        )

    def build_agent_config(self) -> AgentConfig:
        return AgentConfig(
            agent_id=CORTEX_AGENT_ID,
            system_prompt=_curator_prompt(self.runtime_context.settings),
            max_steps=4,
            max_tokens=_MAX_OUTPUT_TOKENS,
        )

    def enable_runtime_tools(self) -> bool:
        return False

    def enable_sandbox(self) -> bool:
        # With code to run, the model spends its steps counting the profile's
        # characters and never answers.
        return False


__all__ = ["CORTEX_AGENT_ID", "CortexAgentSpec"]
