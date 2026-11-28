---
title: Composing Agents Under One Host
description: How a flat pool of agents gets composed into hosts, how the built-in companion classifies each message and routes it to one agent, and how a conversation's board carries context between them.
date: 2026-06-10
author: imsid
tags:
  - internals
  - multi-agent
---

# Composing Agents Under One Host

A Mash deployment is a flat pool of agents plus the hosts composed over them:

```python
pool = (
    HostBuilder()
    .agent(PilotSpec(), metadata=AgentMetadata(...))
    .agent(
        CliCopilot(),
        metadata=AgentMetadata(
            display_name="CLI Copilot",
            description="Answers questions about the mash CLI.",
            capabilities=["cli commands", "repl usage"],
            usage_guidance="Use for CLI-specific questions.",
        ),
    )
    .agent(ApiCopilot(), metadata=AgentMetadata(...))
    .host(Host(host_id="guide", agents=("pilot", "cli-copilot", "api-copilot")))
    .build()
)
```

Each spec becomes a full `AgentRuntime` with its own model, tools, config, and memory scope, everything this series has covered. When the host starts, each one runs in its own process, a subprocess of the host. The builder also registers one agent the app never writes: `companion`, the built-in router. The pool is the unit of deploy, and a `Host` is the unit of composition.

## Hosts are data

A `Host` names a set of agents and, optionally, workflows, all by id. Every member is the same kind of member. A `Host` is an immutable value, defined in code at build time like above, or on a running pool over the control API:

```bash
curl -X PUT http://127.0.0.1:8000/api/v1/hosts/cli-help \
  -d '{"agents": ["cli-copilot"], "workflows": []}'
```

An event posted to a host (`POST /v1/sessions/{session_id}/events` with its `host_id`) runs as a request on the companion, which snapshots `{host_id, agents, workflows}` when the event starts. The snapshot rides in the request's metadata on its `invoke_agent.start` event, so a crashed request recovers with the composition it started with, even if someone re-`PUT` the host mid-flight. Redefining a host only affects events that start later.

An agent can be in any number of hosts at once. Hosts are a few strings, so they're cheap to create: a client application can compose a host per task, post a few events to it, and forget it.

## Metadata and the classifier

`AgentMetadata` is required at registration; `register_agent` rejects an agent without it. The companion routes by it. It runs no agent loop: for each message its request makes one structured output call whose only field is an enum.

```python
# src/mash/agents/companion/classifier.py
def classifier_schema(choices: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {"route": {"type": "string", "enum": list(choices)}},
        "required": ["route"],
        "additionalProperties": False,
    }
```

The choices are the host's agent ids, its workflow ids, `about` and `unclear`. The model's input has four parts: `AGENTS`, one line per agent with its display name and description and then its capabilities and usage guidance; `WORKFLOWS`; `BOARD`, the conversation so far; and `MESSAGE`. The prompt tells it that a follow-up on an earlier entry goes to the agent that wrote that entry. The model can only answer with one of the enum's values, so a route always names something the host has.

Routing quality is therefore a metadata surface. Vague `usage_guidance` produces vague routing, and two agents with overlapping descriptions produce `unclear`.

A workflow's agent step runs on its agent directly, without the companion.

## Routing to an agent

When the choice is an agent, the companion submits that agent's request and ends. The request runs in the event's session, with a `parent` of kind `conversation` that names the companion's request and records the choice:

```python
# src/mash/runtime/engine/route.py
route = {"choice": agent_id, "picked_by": picked_by}
parent = {
    "kind": "conversation",
    "request_id": run.request_id,
    "agent_id": self.companion_id,
    "session_id": run.session_id,
    ...
    "route": route,
}
```

Each agent runs in its own process, so this is an HTTP call: the companion's process posts the request to the host's `/h2a` relay with its agent token. The relay accepts a `conversation` parent only from the companion, only in the parent request's session, and only for an agent in the `agents` of the host snapshot stored with the parent request. It copies the parent's app and policy onto the routed request, so the companion cannot widen its host or act for another app.

The companion's request ends with `routed` in its response metadata, naming the agent and the request. The host's `EventService` watches the event: it follows the companion's request, sees `routed`, and follows the routed request to its end. The routed request's answer, approvals and questions reach the user on the event's stream with no model call in between. Its frames follow the companion's, numbered on from the companion's last, so a client resumes the whole event with one `?after=`. The event's outcome is the routed request's.

The other choices end on the companion's request. `about` answers from the host's descriptions with no model call. `unclear` asks the user to pick an agent with a `choice` interaction, then routes to the one picked, with `picked_by` set to `user`. A workflow choice makes a second structured output call whose schema is the workflow's input with every field nullable, asks the user for each required field it could not fill, runs the workflow and waits for it.

## The board

The agents a conversation reaches share its context through the board. A conversation's board is the companion session's turns in order, numbered by `seq`. Every routed request writes one entry when it commits: the user's message, its reply, and its agent as the author. A workflow route writes one entry with the run's input and outcome. Tool calls, tool results and thinking stay in each request's event log.

A routed request reads the board when it loads its context: the latest summary entry and every entry after it, in full, each headed with its number and author.

```text
[entry 1 · cli-copilot]
how do I resume a session?
cli-copilot: Run /resume and pick it from the list.

[entry 2 · api-copilot]
and over the API?
api-copilot: Post the next event to the same session id.
```

The context load records the position it read, `board.up_to`, so a recovered request rebuilds the same context even after later entries land. A routed request also gets `read_board` and `search_board` over its own session, for entries before the latest summary.

Each entry records `tokens`, the size of its request's context, and `board_tokens`, the board's size since its last summary. Before it routes a message, the companion checks the last entry: once `board_tokens` reaches its `compaction_token_threshold` (100,000), it writes one summary entry with its own model. The next routed request starts from that summary. No other agent compacts, since no other agent keeps history of its own: a request outside a conversation, such as a workflow step, starts from its system prompt and its message.

```mermaid
flowchart TD
    E["event in session s-1\n(host: guide)"]
    C["process: companion\nclassifier call"]
    R["host /h2a relay\nchecked against the snapshot"]
    A["process: cli-copilot\nreads the board"]
    B["board: s-1 turns\nentry 1, entry 2, ..."]
    E --> C
    C -- "routed request\n(parent: conversation)" --> R
    R --> A
    C -. "reads" .-> B
    A -. "reads, writes one entry" .-> B
```

Every step of the companion's request records its output as an event with a dedupe key: the board position, the classifier's choice, the workflow input, each answer. The routed request's id is a UUID5 of the companion's request id. A recovered companion request reads its choice back instead of asking the model again, and resubmitting the same id returns the request it already started. Cancelling the event cancels the companion's request and the request it routed.

## The second registration kind

Besides pooled agents, deployments can carry **workflow-only agents**, specs registered through `HostBuilder.workflow(...)` (or `register_workflow_agent`) that exist to execute workflow tasks. They're full runtimes, but they're hidden from public agent listings and can't be named in a host, so the companion can't route to them and clients can't address them. They surface in the next post.

The bundled eval agent uses the normal registration kind instead. It appears in the agent catalog so the spec behind its workflow steps is inspectable, and every pool includes it plus Masher's trace-digest, eval-curation, eval-generation, and scoring workflows.

## Shared infrastructure

The pool owns the stores, as [the runtime store post](persistence-store.md) covered: every agent using the default `build_memory_store()` shares one pool, one LISTEN connection, and one memory connection, regardless of agent count.

Sharing stops at infrastructure. Runtime events carry the agent's id, and the board belongs to a conversation, not to an agent: every agent the companion routes to in a session reads the same board, and the same agent reads a different board in another session. The agent's own state between requests is what its tools keep, such as files in its sandbox folder, and what [Cortex](cortex.md) holds for the app.

Routing covers work that arrives as conversation. Scheduled, repeatable pipelines get their own layer, built from the same parts, and that's the next post.

*Next: [Workflows as Step Pipelines](workflows-as-step-pipelines.md).*
