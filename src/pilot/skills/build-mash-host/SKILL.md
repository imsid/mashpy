---
name: build-mash-host
description: Put several Mash agents and workflows on one host that the companion routes.
---

# Build a Mash Host

You are helping a developer put several Mash agents behind one entry point.
The model to keep in mind:

| Concept | Role |
|---|---|
| `Host` | The agents and workflows deployed together: the unit of deploy |
| `companion` | The built-in agent every host has; every event starts on it and it routes the message |
| `AgentMetadata` | Required self-description each agent's spec returns from `build_metadata()`; the companion routes by it |
| `HostBuilder` | Fluent builder that registers agents and workflows and builds the `Host` |

Every agent and workflow added on the builder is a member: the companion
decides, per user message, which one runs, waits for it and returns the
answer. To serve a different set of agents, deploy another host.

This skill covers the host and routing. For scaffolding each individual agent
(tools, LLM provider, `AgentConfig`, env vars, serving), load
`build-mash-agent`; for durable step pipelines, load `build-mash-workflow`.

## Step 1: Register the agents and workflows

```python
from mash import HostBuilder


def build_host():
    return (
        HostBuilder()
        .agent(BillingAgent())
        .agent(ResearchAgent())
        .workflow(MY_PIPELINE)   # optional; the companion can route to it too
        .build()
    )
```

Each agent's spec describes it in `build_metadata()`:

```python
class ResearchAgent(AgentSpec):
    def build_metadata(self) -> AgentMetadata:
        return AgentMetadata(
            display_name="Research Agent",
            description="Handles deep research queries.",
            capabilities=["web search", "document analysis"],
            usage_guidance="Research-heavy questions.",
            examples=["compare our pricing with the top three competitors"],
        )
```

Registration rejects an agent whose spec returns no metadata. Write it like
routing documentation, not marketing copy: the companion's model reads it to
decide which agent gets a message. `examples` are listed under the agent in
the companion's prompt. `companion_visible=False` keeps an agent off that
list; it is still reached when a message names it. Give each
workflow `metadata={"display_name": ..., "description": ...}` so the
companion can choose it. See `build-mash-workflow` for defining them.

The companion needs a model: it picks a provider from `GEMINI_API_KEY`,
`OPENAI_API_KEY`, `ANTHROPIC_API_KEY` or `OSS_BASE_URL`, and
`COMPANION_AGENT_<PROVIDER>_MODEL` overrides the model. On Gemini it routes
with `thinking_level` `low`; `COMPANION_AGENT_THINKING_LEVEL` sets another.

## How routing works

Every message to a host is an event in a session. Each event starts as a
request on the companion, which picks one of the host's agents from their
`AgentMetadata` (the built-in `workflow-manager` runs the workflows, listed
from their workflow `metadata` descriptions), or answers the message itself
when no agent fits, such as "what can you do". The picked agent runs in the conversation's session and reads every
earlier entry there, whichever agent wrote it. A vague `description` or
`usage_guidance` produces vague routing.

```bash
curl -X PUT http://127.0.0.1:8000/api/v1/policies/dev \
  -H "Content-Type: application/json" -d '{"sandbox": true}'

curl -X POST http://127.0.0.1:8000/api/v1/sessions/s-1/events \
  -H "Content-Type: application/json" \
  -d '{"event_id": "e-1", "app_id": "my-app", "policy_id": "dev",
       "message": "find recent papers"}'
# -> {"event_id": "e-1", "request_id": "...", "status": "queued", "seq": 1, ...}
```

Stream results from `GET /api/v1/sessions/s-1/events/e-1/stream`. A
session's events run one at a time.

## From the CLI

```bash
mash host serve --host-app my_app.spec:build_host --port 8000
mash connect --api-base-url http://127.0.0.1:8000 --api-key secret \
  --app-id my-app --policy-id dev
mash browse      # the agents and workflows the companion routes to
mash repl
```

## Reference Documentation

- Runtime & hosting: `src/mash/runtime/README.md`
- How routing works: `docs/posts/companion.md`
- Events, sessions and the HTTP flow: `docs/posts/events-and-sessions.md`
- API server: `src/mash/api/README.md`
- CLI: `src/mash/cli/README.md`
