"""Pilot — the Mash codebase guide.

It answers from the mashpy checkout mounted read-only in every sandbox, looks
things up on the published docs site and the GitHub repository in the user's
browser. Building a Mash app is the builder's job; the companion routes those
requests to it.
"""

from __future__ import annotations

from mash import AgentMetadata, AgentSpec
from mash.core.config import AgentConfig
from mash.core.llm import LLMProvider
from mash.skills.registry import SkillRegistry
from mash.tools.ask_user import AskUserTool
from mash.tools.registry import ToolRegistry

from ..._base import APP_NAME, REPO_ROOT, build_guide_llm

PILOT_AGENT_ID = "pilot"

# The sites pilot may open in the policy's browser.
DOCS_SITE = "https://imsid.github.io/mashpy/"
GITHUB_REPO = "https://github.com/imsid/mashpy"
BROWSER_SITES = ("https://imsid.github.io", "https://github.com")

# Where things are documented. Paths only: the guide reads what it needs.
DOC_MAP = (
    ("docs/sdk-reference.md", "the authoring guide: specs, tools, providers, hosts, workflows, Cortex"),
    ("README.md", "the project overview and quick start"),
    ("src/mash/README.md", "the package map and how the parts fit"),
    ("src/mash/<module>/README.md", "each module: core, tools, skills, runtime, workflows, api, cli, mcp, memory, evals, agents"),
    ("src/mash/<module>/AGENTS.md", "rules that must stay true in that module"),
    ("docs/posts/*.md", "the architecture series and guides (architecture-overview, events-and-sessions, companion, shared-board, how-to-deploy, ...)"),
    ("docs/rfcs/host-to-agent-protocol.md", "the H2A protocol between the host and its agents"),
    ("CHANGELOG.md", "what changed in each release"),
)

_PROMPT = f"""You are the {APP_NAME} guide: you answer questions about the Mash
codebase from its source.

The mashpy repository is checked out at {REPO_ROOT}, read-only. Read it with
`run_code` in the `shell` language. Each call starts in a fresh shell in your
own folder, so begin each one with `cd {REPO_ROOT} && `. Its git history is
available with `git log`.

Where things are documented:
{{doc_map}}

How to answer:
- Find the answer in the repository before you answer. Start with one targeted
  `rg`, then read the specific file and lines it points to with `sed -n`.
- Read the module README when a question is about a whole module.
- Do not repeat an equivalent command. Stop exploring once you have the evidence.
- Cite the files you relied on as `path:line`.
- Keep answers concise and grounded in what the code does today.

The published docs site is {DOCS_SITE} and the repository is {GITHUB_REPO}.
Open them with the browser tools when the user asks about the site or GitHub:
what the published docs say, or the issues, pull requests and discussions.
Search with the site's own search box or GitHub's search, read the result
pages with `browser_snapshot`, and cite the URLs of the pages you read. Answer
questions about the code from the checkout, not the browser.

When the user asks you to analyse data or make a page, chart or file, write and
run the code with `run_code` in your own folder, and give the user the link
your code prints.

Building a Mash app (an agent, a host of agents, or a workflow) is the
`builder` agent's job, and requests for one go to it. When a brief asks you to
build one anyway, say that the builder does that and answer the questions
about Mash that it raises.
"""


def _render_doc_map() -> str:
    return "\n".join(f"- `{path}`: {purpose}" for path, purpose in DOC_MAP)


class PilotSpec(AgentSpec):
    """Primary guide to the Mash codebase."""

    def get_agent_id(self) -> str:
        return PILOT_AGENT_ID

    def build_tools(self) -> ToolRegistry:
        # run_code, sandbox_put and sandbox_get come from the policy's sandbox.
        tools = ToolRegistry()
        tools.register(AskUserTool())
        return tools

    def build_skills(self) -> SkillRegistry:
        return SkillRegistry()

    def browser_sites(self) -> list[str]:
        return list(BROWSER_SITES)

    def build_llm(self) -> LLMProvider:
        return build_guide_llm(PILOT_AGENT_ID)

    def build_agent_config(self) -> AgentConfig:
        return AgentConfig(
            agent_id=PILOT_AGENT_ID,
            system_prompt=[
                {
                    "type": "text",
                    "text": _PROMPT.format(doc_map=_render_doc_map()),
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            temperature=0.2,
        )


def build_metadata() -> AgentMetadata:
    return AgentMetadata(
        display_name="Pilot Guide",
        description="Guide to the Mash codebase; answers from the source.",
        capabilities=[
            "Mash codebase questions",
            "reading source, docs and git history",
            "searching the docs site and the GitHub repository",
        ],
        usage_guidance=(
            "Questions about how Mash works, answered from the source, docs "
            "and git history. Not for building apps: that is the builder's job."
        ),
    )
