---
title: Companion
description: What a host is made of, and how the built-in companion classifies each message and routes it to one agent or workflow, composes workflows, and reports on runs when they end.
date: 2026-12-03
author: imsid
tags:
  - architecture
  - routing
---

# Companion

The team bot's host has two agents and one workflow. Alice's
`pull last week's churn` belongs to the analyst. Carol's
`what are competitors charging for a team plan?` belongs to the researcher.
`run the weekly metrics digest` is a workflow, and
`watch their team plan price every hour today` is a workflow nobody has
written yet. `what can you do?` needs no agent at all. The Slack bot posts every one of these to the same host and
never names an agent.

Every event to a host starts on the built-in companion, which picks where the
message goes. This post covers what a host is made of and how the companion
routes.

## The host

A deployment is one host: the agents and workflows the app registers on the
builder.

```python
host = (
    HostBuilder()
    .agent(AnalystAgent(), metadata=AgentMetadata(
        display_name="Analyst",
        description="Answers product metrics questions from the analytics replica.",
        capabilities=["signups", "churn", "revenue", "SQL"],
        usage_guidance="Questions about the product's own numbers.",
    ))
    .agent(ResearchAgent(), metadata=AgentMetadata(...))
    .workflow(WEEKLY_METRICS)
    .build()
)
```

Every agent and workflow added this way is a member: something the companion
can route to. A host with one agent is how an app talks to that agent. The
builder also registers `companion`, an agent the app never writes, which
routes and is never a route itself. `enable_evals()` adds its two workflows as
members. Its agents, and Cortex's, are registered without being members.

Each agent runs in its own process, and each of those processes builds the
same host from the app's code. The companion's process reads the member list
from its own copy, so the host and the companion always agree on what can be
routed to. A deploy that changes the agents changes the list for every event
after it.

## The classifier

The companion runs no agent loop. Its request makes one structured output
call whose only field is an enum:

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

For the team bot the choices are `analyst`, `researcher`, `weekly-metrics`,
`compose`, `runs`, `schedule`, `about` and `unclear`. The model can only
answer with one of them, so a route always names something the host has.
`compose` is for work to repeat or watch for over time, or a multi-step job
no single agent or workflow does. `runs` is for questions about the workflow
runs the conversation started. `schedule` is for changing one of the
conversation's schedules: moving its times, ending it later or never,
changing its input, or pausing, resuming or cancelling it. A second call
picks the schedule and the change, and the host applies it only to that
conversation's schedules.

The input has four sections: `AGENTS`, one line per agent with its display
name and description, then its capabilities and usage guidance; `WORKFLOWS`,
each with its `display_name` and `description` from the workflow's metadata;
`BOARD`, the conversation's entries so far; and `MESSAGE`. The prompt tells
the model that a follow-up on an earlier entry goes to the agent that wrote
that entry. When Bob replies `break it down by plan`, the board shows the
churn entry with `analyst` as its author, and the follow-up goes there.

Routing quality depends on the metadata. Two agents with overlapping
descriptions produce `unclear`, and vague `usage_guidance` produces vague
routes. The analyst's guidance says "the product's own numbers" and the
researcher's says "anything outside the product's data", which keeps the two
apart.

The classifier runs on the companion's own model, picked like masher's
agents from whichever provider key is set. `COMPANION_AGENT_<PROVIDER>_MODEL`
overrides it.

## Routing to an agent

When the choice is an agent, the companion starts that agent's request and
ends. The routed request runs in the event's session with the message
unchanged and the event's `context`, `metadata` and `structured_output`. Its
`parent` names the companion's request and records the choice:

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

Each agent runs in its own process, so starting the request is an HTTP call.
The companion's process posts it to the host's `/h2a` relay with its agent
token. The relay accepts a `conversation` parent only from the companion, only
in the parent request's session, and only for one of the host's member
agents. It copies the parent's app and policy onto the routed request. The
companion cannot reach past the host's members or act for another app or
policy. A routed agent also gets two tools for the conversation's runs,
`workflow_runs` and `cancel_workflow_run`, which go through the same relay and
reach only the runs its own session started.

The companion's request ends with `routed` in its response metadata, naming
the agent and the request. The host's `EventService` sees it and follows the
routed request to its end. The analyst's answer, its approval prompt and its
questions reach Alice on the event's stream directly, with no model call in
between, and the event's outcome is the analyst's.

```mermaid
sequenceDiagram
    participant Bot as Slack bot
    participant Host as host (EventService)
    participant Comp as companion process
    participant Relay as host /h2a relay
    participant An as analyst process

    Bot->>Host: POST .../events
    Host->>Comp: start the companion's request
    Comp->>Comp: read board, classify → analyst
    Comp->>Relay: start routed request (parent: conversation)
    Relay->>An: request, with the parent's app and policy
    Comp-->>Host: end, routed {agent_id, request_id}
    Host->>An: follow the routed request
    An-->>Bot: frames on the event's stream
```

## The other routes

`about` answers from the host's agent and workflow descriptions with no model
call: "I pass each message to the agent or workflow that fits it", then the
list.

`unclear` asks the user to pick one of the host's agents with a `choice`
interaction, then routes to the one picked, with `picked_by` set to `user`.

An event can skip the classifier. Post it with `agent_id` set to one of the
host's agents and the companion routes it there with no model call, with
`picked_by` set to `caller`. It covers that one message; the next one is
classified again. In the CLI, start a message with `@pilot` to do the same.

A workflow choice makes a second structured output call. Its schema is the
workflow's input schema with every field made nullable, and its prompt says
to use only values the message or the board states. For
`run the weekly metrics digest`, `week_start` comes back null, so the
companion asks: "To run Weekly metrics digest I need week_start: The Monday
the week starts on, as YYYY-MM-DD". The answer is coerced to the field's JSON
type. The companion starts the run through the relay under the event's app
and policy, with the event's session as the run's origin, and returns at
once. Its reply says the run started, with its input, and that its result
will come back to the conversation. It writes one board entry with
that reply. The run's steps never read or write the board.

`compose` makes the workflow first. One structured output call writes it from
the host's agents, its registered code steps, and short sandbox programs: up to
six steps, a workflow input, an optional schedule, and `max_attempts`. The
schedule is a 5-field `cron` in UTC, an optional `until_in_seconds`, and
`run_now`. The prompt asks for UTC times: the model converts a time only when
the user names a zone. `every morning at 7 UTC` becomes `0 7 * * *`; `tell me
when the build passes` becomes `*/10 * * * *` with `run_now` and a few hours
of `until_in_seconds`. Schemas come back as JSON text and are parsed after
the call. The companion checks the cron and the definition with
`validate_definition`, against the host's agents and code steps, and on a
failure calls again once with the error. The relay checks both again. It asks
for any required input still missing, then starts the run like a workflow
route, or creates the schedule when the plan has a cron. The reply for a
schedule gives its id, its cron and its next run. Either way it writes the
same kind of board entry, with the definition in its metadata.
[Workflows](workflows-as-step-pipelines.md#composed-workflows) covers what a
composed run looks like.

`runs` answers with no model call. It lists the conversation's schedules,
with each one's cron, status, next run and last output, then its runs, with
each one's status, schedule, output and error, newest first.

## Run reports

A run the companion started reports back to the thread with an exit event
when it ends. A schedule's run reports when its last step says `notify: true`
or it fails, and the schedule reports once when it ends. The event's `source`
is `workflow`, and the companion doesn't classify it. It makes one structured
output call with `REPORT_PROMPT`, which asks for a few sentences to the user
about what the run found, or why it failed or was cancelled, or why the
schedule ended or paused. The input is the board, which holds the user's
request and the start entry, and the run as it ended, from the event's
metadata: the workflow, its input, status, error and up to 8,000 characters
of its output, and for a schedule its cron, status and next run.

The companion writes one board entry with the event line and the report,
labelled `workflow exit`, and ends with the report as the event's response.
A run's result never reaches an agent as a user message and never starts
another run. When Carol replies `ok, what's the annual price?`, that is a
normal event, and it routes with the report on the board.

## Recovery

Every step of the companion's request records its output as an event with a
dedupe key: the board position it read, the classifier's choice, the workflow
input, the composed workflow, each answer, the report. A companion request
recovered after a crash reads its choices back and makes no second model
call. A run starts under the dedup key `{request_id}-route`, so a recovered
request gets back the run it started, and a board entry written again inserts
nothing.

The routed request's id is a UUID5 of the companion's request id:

```python
# src/mash/runtime/engine/route.py
def routed_request_id(request_id: str) -> str:
    """The id of the agent request the companion's ``request_id`` routes to."""
    return str(uuid.uuid5(ROUTE_NAMESPACE, f"{request_id}:route"))
```

Resubmitting it returns the request already started, so a crash between
starting the analyst's request and ending the companion's starts nothing
twice. Cancelling the event cancels the companion's request and the request
it routed to.

## Where agents meet

A workflow's agent step runs on its agent directly, without the companion,
and the routed request is the only path from the companion into an agent.
Each agent in the host is a separate process with its own model, tools and
sandbox folder, and none of them calls another. What they share is the
conversation: the analyst and the researcher answer in the same thread, and
each reads what the other said. That shared record is the board, and it's
the next post.

*Next: [Shared Board](shared-board.md).*
