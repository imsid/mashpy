---
title: "Lesson 1: Write the Agent Spec"
description: Write the organizer agent's spec by hand, with its prompt, two tools, a skill, a model provider and the host that holds it.
date: 2026-12-03
author: imsid
tags:
  - course
  - agents
---

# Lesson 1: Write the Agent Spec

A Mash agent is a subclass of `AgentSpec`. Each method returns one part of the
harness: the tools the model may call, the skills it may load, the model
provider, and the config that carries the system prompt. Mash runs the loop
and calls these methods when it builds the agent.

This lesson writes the `organizer` agent one part at a time and ends with a
host that holds it. The next lesson deploys that host.

## Create the project

By the end of this lesson the project looks like this:

```text
organizer/
├── pyproject.toml
├── downloads/            demo files for the agent to organize
└── organizer/            the Python package
    ├── __init__.py
    ├── tools.py
    ├── spec.py
    └── skills/
        └── organize-downloads/
            └── SKILL.md
```

Start with the project folder and an empty package:

```bash
mkdir -p organizer/organizer && cd organizer
touch organizer/__init__.py
```

Write `pyproject.toml`. Hatchling packages every file inside `organizer/`, so
the skill's `SKILL.md` ships with the code when the app is installed in the
Docker image.

```toml
[project]
name = "organizer"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = ["mashpy"]

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"
```

Install mashpy and the project into a virtual environment:

```bash
uv sync
```

Make the demo folder the agent will organize:

```bash
mkdir downloads && cd downloads
touch invoice-march.pdf notes.txt budget.xlsx screenshot.png photo.jpg \
      Slack.dmg archive.zip mystery.bin
cd ..
```

## The tools

A tool is what the model can do. The model sees three things about each one:
its name, its description and a JSON schema for its arguments. It never sees
your code. When it decides to use a tool, it returns a call with arguments
that match the schema, and Mash runs your function with them and gives the
result back to the model on the next turn.

`organizer` has two tools. `list_files` reads the folder. `move_file` changes
it, so it is the one that asks for permission.

```python
## organizer/tools.py

import os
import shutil
from pathlib import Path

from mash.tools.base import FunctionTool, ToolResult


def downloads_root() -> Path:
    return Path(os.environ["ORGANIZER_DOWNLOADS"]).resolve()


def resolve(relative: str) -> Path:
    """Turn a path the model gave into a path inside the Downloads folder."""
    root = downloads_root()
    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise ValueError(f"{relative} is outside the Downloads folder")
    return path


async def list_files(args):
    root = downloads_root()
    lines = []
    for path in sorted(root.rglob("*")):
        if path.is_file():
            lines.append(f"{path.relative_to(root)}  {path.stat().st_size} bytes")
    return ToolResult.success("\n".join(lines) or "The folder is empty.")


async def move_file(args):
    try:
        src = resolve(args["src"])
        dest = resolve(args["dest"])
    except ValueError as exc:
        return ToolResult.error(str(exc))
    if not src.is_file():
        return ToolResult.error(f"{args['src']} is not a file")
    if dest.exists():
        return ToolResult.error(f"{args['dest']} already exists")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(src, dest)
    return ToolResult.success(f"Moved {args['src']} to {args['dest']}")


LIST_FILES = FunctionTool(
    name="list_files",
    description=(
        "List every file in the Downloads folder, with its path relative to "
        "the folder and its size."
    ),
    parameters={"type": "object", "properties": {}},
    _executor=list_files,
)

MOVE_FILE = FunctionTool(
    name="move_file",
    description=(
        "Move one file inside the Downloads folder. Paths are relative to the "
        "folder. Missing folders in dest are created. Fails if dest exists."
    ),
    parameters={
        "type": "object",
        "properties": {
            "src": {"type": "string", "description": "The file to move, such as invoice.pdf"},
            "dest": {"type": "string", "description": "Where it goes, such as Documents/invoice.pdf"},
        },
        "required": ["src", "dest"],
    },
    requires_approval=True,
    parallel_safe=False,
    _executor=move_file,
)
```

The parts that matter for the harness:

- **The folder comes from the environment.** `ORGANIZER_DOWNLOADS` names the
  folder. In the next lesson it points at a folder mounted into the container.
- **Your code keeps the model inside the folder.** `resolve` refuses any path
  that ends up outside `ORGANIZER_DOWNLOADS`, such as `../.ssh/id_rsa`. The
  model chooses the arguments, and the tool decides what they are allowed to
  reach.
- **Errors are results.** `ToolResult.error(...)` goes back to the model as a
  failed tool call with your message, and the model reads it and tries
  something else. Mash also catches an exception raised inside a tool and
  returns it as a failed call (`Error executing tool: ...`), so a bug in a
  tool never stops the loop. Returning the error yourself lets you write a
  message the model can act on.
- **`requires_approval=True`** makes every `move_file` call wait for the user.
  Mash pauses the request after the model plans the call and before your
  function runs, and asks the user to approve, deny or skip it. A denied or
  skipped call never runs; the model gets an error result saying so. An
  approval that nobody answers is a denial after 300 seconds.
- **`parallel_safe=False`** stops Mash from running two moves in the same turn
  at once. `list_files` only reads, so it keeps the default and can run beside
  other calls.

## The skill

A skill is a markdown file of instructions the agent loads only when it needs
them. The system prompt goes into every model call. A skill's name and
description are listed in the `Skill` tool that Mash adds to the agent, and its
body enters the conversation only when the model calls `Skill` with that name.
The folder rules are long and only matter when the user asks for a cleanup, so
they belong in a skill.

Each skill gets its own folder under `organizer/skills/`:

```bash
mkdir -p organizer/skills/organize-downloads
```

```markdown
<!-- organizer/skills/organize-downloads/SKILL.md -->
---
name: organize-downloads
description: The folder rules to follow when organizing the Downloads folder.
---

# Organize Downloads

1. Call `list_files` once to see everything in the folder.
2. Put each file at the top level into one of these folders, by extension:
   - `Documents`: .pdf, .doc, .docx, .txt, .md, .csv, .xlsx
   - `Images`: .png, .jpg, .jpeg, .gif, .svg, .heic
   - `Installers`: .dmg, .pkg, .exe, .msi
   - `Archives`: .zip, .tar, .gz, .7z
   - `Other`: anything else
3. Keep each file's name. Never rename or delete a file.
4. Leave files that are already inside a folder where they are.
5. Move one file per `move_file` call.
6. When you are done, reply with a short table of what moved where, and list
   any moves the user denied.
```

The frontmatter's `name` is what the model passes to `Skill`, and its
`description` is how the model decides when to load it.

## The spec

The spec puts the pieces together. Each method below is one part of the
harness.

```python
## organizer/spec.py

from pathlib import Path

from mash import AgentMetadata, AgentSpec, HostBuilder
from mash.core.config import AgentConfig
from mash.core.llm import GeminiProvider
from mash.skills import SkillRegistry
from mash.tools.registry import ToolRegistry

from .tools import LIST_FILES, MOVE_FILE

SKILLS_DIR = Path(__file__).parent / "skills"

PROMPT = """You organize the user's Downloads folder.

You can see the folder only through your tools. Call `list_files` to see what
is in it, and `move_file` to move a file. Every path is relative to the
Downloads folder.

When the user asks you to organize or tidy the folder, load the
`organize-downloads` skill first and follow it.

Each move waits for the user to approve it. If the user denies a move, leave
that file where it is and go on with the rest.
"""


class OrganizerSpec(AgentSpec):
    def get_agent_id(self):
        return "organizer"

    def build_metadata(self):
        return AgentMetadata(
            display_name="Organizer",
            description="Lists and organizes the files in the user's Downloads folder.",
            capabilities=["list files", "move files", "organize Downloads"],
            usage_guidance="Anything about the files in the Downloads folder.",
        )

    def build_tools(self):
        tools = ToolRegistry()
        tools.register(LIST_FILES)
        tools.register(MOVE_FILE)
        return tools

    def build_skills(self):
        skills = SkillRegistry()
        for skill in skills.get_custom_skills(SKILLS_DIR):
            skills.register(skill)
        return skills

    def build_llm(self):
        return GeminiProvider(agent_id="organizer")

    def build_agent_config(self):
        return AgentConfig(agent_id="organizer", system_prompt=PROMPT)

    def enable_sandbox(self):
        return False
```

### The prompt

`build_agent_config` returns an `AgentConfig` whose `system_prompt` opens every
model call. Keep it to what the agent is for, what its tools are, and the
rules that apply to every request. This one tells the model that its tools are
its only view of the folder, when to load the skill, and what to do after a
denial.

### The tools and skills

`build_tools` registers the two tools in a `ToolRegistry`. `build_skills`
finds every folder under `skills/` that holds a `SKILL.md` with
`get_custom_skills` and registers each one. With at least one skill
registered, Mash gives the agent the `Skill` tool.

### The provider

`build_llm` picks the model. `GeminiProvider` reads `GEMINI_API_KEY` from the
environment and uses the model in `GEMINI_MODEL`, or `gemini-3.5-flash` when
that is unset. Pass `model="..."` to pin one in code. `AnthropicProvider` and
`OpenAIProvider` take the same `agent_id` argument and read
`ANTHROPIC_API_KEY` and `OPENAI_API_KEY`; the rest of the spec stays the same
when you switch.

### The sandbox

Mash can give an agent a sandbox container where it runs code it writes, with
the `run_code` tool. `organizer` needs only the two tools above, so
`enable_sandbox` returns `False` and the model can do nothing outside them.

## The host

A host is what you deploy. It holds one or more agents, and every message
sent to it goes first to the built-in companion, which picks the agent that
handles it. The companion picks by the `AgentMetadata` each agent's spec
returns from `build_metadata()`, which `OrganizerSpec` defines above. A host
with one agent still has a companion, and every message reaches `organizer`
through it.

Add `build_host` at the bottom of `spec.py`:

```python
## organizer/spec.py (continued)

def build_host():
    return HostBuilder().agent(OrganizerSpec()).build()
```

Check that the host builds. This imports your spec and assembles the host
without starting it, so it needs no database and no API key.

```bash
uv run python -c "from organizer.spec import build_host; build_host(); print('ok')"
```

## How the pieces fit

```mermaid
flowchart LR
    U["User"] -->|"1"| CLI["mash REPL"]
    CLI -->|"2"| H["Host"]
    H -->|"3"| M

    subgraph A["organizer: the harness you wrote"]
        M["Call the model<br/>prompt + conversation"] -->|"4"| T["Run the tool<br/>or load the skill"]
        T -->|"5"| M
    end

    M -->|"6"| H
    H --> CLI --> U
```

1. You type a message in the REPL.
2. The REPL sends it to the host, and the companion picks `organizer`.
3. The host starts a request on `organizer`.
4. Mash calls the model with the system prompt and the conversation. If the
   model asks for a tool, Mash runs your function. If it asks for `Skill`,
   Mash loads the skill's instructions. `move_file` first waits for you to
   approve it in the REPL.
5. The result goes back into the conversation and the loop returns to step 4.
6. When the model replies without a tool call, the loop ends and the reply
   goes back through the host to the REPL.

Everything inside the box is what this lesson wrote: the provider and prompt
in `build_llm` and `build_agent_config`, the tools in `build_tools`, the skill
in `build_skills`. The host starts in the [next lesson](deploy.md), inside a
Docker container next to Postgres.
