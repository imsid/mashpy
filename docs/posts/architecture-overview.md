---
title: Architecture Overview
description: The parts of a Mash deployment and how one Slack message moves through them, from the event the app posts to the board entry the next agent reads.
date: 2026-11-28
author: imsid
tags:
  - product
  - architecture
---

# Architecture Overview

Alice types `@bot pull last week's churn` in a thread in the `#growth`
channel. The Slack bot posts that message to Mash, and a few seconds later an
approval prompt appears in the thread. Alice approves it and the answer
arrives. Bob replies in the same thread with `@bot break it down by plan`,
and a different request picks up with her context.

This post names each part of a Mash deployment that the message passes
through, in the order it reaches them. Each part has a post of its own in the
Architecture series, and this one links to them.

## The pieces

| Piece | What it is | In the team bot |
|---|---|---|
| App | The application posting events, named by `app_id`. It scopes memory. | The `#growth` channel, app `growth` |
| Event | One input to a host: a message, posted to a session. | Alice's message |
| Session | One conversation. Its events run one at a time, in order. | The Slack thread |
| Policy | A named resource that owns a sandbox and a browser and sets what agents may use. | Policy `growth` |
| Pool | The agents and workflows deployed together. | `analyst`, `researcher`, `weekly-metrics` |
| Host | A composition over the pool that events are posted to. | Host `team-bot` |
| Companion | The built-in agent every event to a host starts on. It routes the message. | Picks `analyst` for the churn question |
| Board | A conversation's entries, one per request, read by every agent routed in it. | What Bob's request reads before it answers |
| Cortex | Per-app memory, built from every session of the app. | What Carol's new thread knows a week later |

## One message, end to end

```mermaid
flowchart TD
    S["Slack bot\n(app: growth)"] -- "POST /sessions/{thread}/events" --> Q["session queue\n(events table)"]
    Q -- "event starts" --> C["companion\nclassifier call"]
    C -- "routed request\nvia /h2a relay" --> A["analyst process\nagent loop"]
    B[("board\nmemory_turns")] -. "reads" .-> C
    B -. "reads at context load" .-> A
    A -- "one entry at commit" --> B
    A -- "run_code" --> X["policy sandbox"]
    A -- "approval" --> S
    L[("runtime_event_log")] -. "every step" .- A
```

**The event.** The bot posts Alice's message to
`POST /api/v1/sessions/slack:C42:1731864100.0001/events` with its `event_id`
(the Slack message timestamp), `host_id: team-bot`, `app_id: growth`,
`policy_id: growth` and the text. The host stores it as a row in the `events`
table and returns a `request_id` derived from the session and event ids. A
redelivered webhook with the same `event_id` returns the same row. The first
event binds the thread to the host and the policy.
[Events and sessions](events-and-sessions.md) covers the queue, the event
statuses and the stream.

**The companion.** When the event reaches the front of its session, the host
starts it as a request on the companion. The companion runs no agent loop. It
makes one structured output call whose only field is an enum of the host's
agent ids, workflow ids, `about` and `unclear`, with the agents' metadata,
the board and the message as input. It picks `analyst`, starts the analyst's
request in the same session through the host's `/h2a` relay, and ends. The
event follows the analyst's request from then on.
[The companion](companion.md) covers routing, workflow routes and recovery.

**The agent process.** Each agent in the pool runs as its own subprocess of
the host (`mash agent serve`) on a localhost port. The analyst's request runs
the think, act, observe loop there: a model call, tool calls, a commit, and
again until the model answers. Every step appends its output to
`runtime_event_log` with a dedupe key. If the process dies, the host restarts
it and the request continues from its events.
[The durable agent loop](durable-agent-loop.md) covers that.

**The approval.** The model calls `run_query`, which has
`requires_approval`. The loop opens an `approval` interaction and waits. The
event's status becomes `waiting`, the bot renders the prompt from the
`request.interaction.create` frame, and Alice's click comes back as a post to
the same events endpoint with the `interaction_id` and `approve`. The wait
survives restarts for as long as the policy allows.
[Human-in-the-loop](human-in-the-loop.md) covers approvals, questions and
browser sign-ins.

**The sandbox.** To build a chart, the analyst calls `run_code`. The call goes
to the host's `/sandbox` relay with the agent's token and the request id, and
the host runs it in the `growth` policy's sandbox, in the analyst's own
folder. The model hands Alice a link to the chart the code wrote.
[Policies: sandbox and browser](policies-sandbox-browser.md) covers what a
policy controls.

**The board.** When the analyst's request commits, it writes one entry to the
conversation's board: Alice's message, the reply, and `analyst` as the author.
Tool calls and results stay in the request's event log. Bob's message is the
next event in the thread. The companion reads the board, routes Bob's
follow-up to the agent that wrote the churn entry, and that request reads the
board at context load, so it knows what Alice asked.
[The shared board](shared-board.md) covers entries, the summary the companion
writes when the board grows, and the board tools.

**Cortex.** A week later Carol opens a new thread. Her session has an empty
board, but the app `growth` has a Cortex if the pool enabled it: a profile
in every request's system prompt and a `search_cortex` tool over entries
built from the channel's earlier sessions. [Apps and Cortex](apps-and-cortex.md)
covers how a build runs and how the app edits the result.

**Workflows.** On Monday the bot posts `@bot run the weekly metrics digest`.
The companion picks the `weekly-metrics` workflow, fills its input from the
message with a second structured output call, asks for any required field it
could not fill, and runs it. A scheduler can also start the same workflow
directly with `POST /api/v1/workflow/weekly-metrics/run`, under an app and a
policy and with no session. [Workflows](workflows-as-step-pipelines.md)
covers the step pipeline.

## The core agent loop

Every agent request runs the same durable request, whether the companion
routed it or a workflow step started it. Inside it, the agent loop thinks,
acts and observes with the request's context, memory, tools and skills, and
ends with a response and optional structured output. It can pause for a
person, and it is resumable, replayable and traced. Code the model writes runs
in the policy's sandbox, the browser tools drive the policy's browser, and
remote tools call the MCP servers the agent connects to.

```
                               api · cli · REPL
                                       ▲
                                       │
                                       ▼
┌─ Host ──────────────────────────────────────────────────────────────────────┐
│                                      │                                      │
│            ┌─────────────────────────┼─────────────────────────┐            │
│            ▼                         ▼                         ▼            │
│      ┌───────────┐            ┌─────────────┐            ┌───────────┐      │
│      │   agent   │            │  companion  │            │ workflow  │      │
│      │           │            │  (events)   │            │           │      │
│      └───────────┘            └─────────────┘            └───────────┘      │
│            │                         ▲                         │            │
│            │   approvals, questions  │ classifier: routes to   │            │
│            │   and answers go back   │ one agent per message   │            │
│            │           ┌─────────────┼─────────────┐           │            │
│            │           ▼             ▼             ▼           │            │
│            │      ┌─────────┐   ┌─────────┐   ┌─────────┐      │            │
│            │      │  agent  │   │  agent  │   │  agent  │      │ agent step │
│            │      └─────────┘   └─────────┘   └─────────┘      │            │
│            │           │             │             │           │            │
│            └───────────┴─────────────┼─────────────┴───────────┘            │
│                                      │ every agent request                  │
│                                      ▼                                      │
│                 ┌─────────────────────────────────────────┐                 │
│                 │          Durable Request                │                 │
│                 │                                         │                 │
│                 │   ┌─ context ─── memory ──┐             │                 │
│                 │   │                       │             │                 │
│                 │   │     Agent Loop        │ ─► response │                 │
│                 │   │ think → act → observe │       ┊     │                 │
│                 │   │                       │       ▼     │                 │
│                 │   └─ tools ───── skills ──┘  structured │                 │
│                 │      │                        output    │                 │
│                 │      │ ▲ user interaction               │                 │
│                 │      │ │ (approval / ask-user /         │                 │
│                 │      │ ▼  browser sign-in)              │                 │
│                 │      │                                  │                 │
│                 │      │  resumable · replayable · traced │                 │
│                 └──────┼──────────────────────────────────┘                 │
└────────────────────────┼────────────────────────────────────────────────────┘
            ┌────────────┴─────────────┬──────────────────────────┐
            │ run_code                 │ browser                  │ MCP tools
            ▼                          ▼                          ▼
┌───────────────────────┐  ┌───────────────────────┐  ┌───────────────────────┐
│ Sandbox: per policy   │  │ Browser: per policy   │  │ MCP servers: your own │
│ workspaces/<agent_id> │  │ Chromium, own profile │  │ remote tools          │
│ files persist         │  │ listed sites only     │  │ web search            │
│ no secrets · no db    │  │ sign-in via live view │  │ listed at startup     │
└───────────────────────┘  └───────────────────────┘  └───────────────────────┘
```

## Processes and trust

The host is one process that serves the API, runs the session queues, and
supervises the agent processes. It holds the API key and `MASH_HOST_SECRET`.
Each agent process holds its own model keys and database connections, and
gets an agent token derived from the secret. Sandboxes and browsers are
Docker containers, one of each per policy, started on first use and stopped
when idle.

The host is the trust boundary. The app authenticates with the API key and
asserts its `app_id` and `policy_id`, and the host stores them on every
request and never shows them to the model. Agents reach the sandbox, the
browser and other agents only through the host's relays, which read the app
and policy from the request as stored. A model cannot pick another policy's
sandbox, and a request the companion routes always carries the companion
request's app and policy. The [H2A RFC](../rfcs/host-to-agent-protocol.md)
specifies the host-to-agent calls.

## Storage

Everything durable is in one Postgres database:

| Tables | What they hold |
|---|---|
| `sessions`, `events` | Each session's host and policy, and every event with its status and outcome |
| `policies` | Policy documents |
| `runtime_request`, `runtime_event_log` | Each request's identity and status, and its ordered events, the only record of a request in flight |
| `memory_turns`, `memory_signals` | Board entries, one per request, and per-turn signals |
| `cortex_app`, `cortex_entry` | Each app's profile and entries |
| `workflow_runs`, `workflow_steps`, `workflow_step_events` | Runs, per-step input and output snapshots, and the step audit trail |

Traces are computed from `runtime_event_log`, which names each event after
the OpenTelemetry span it opens or closes, and can be exported over OTLP.
[Reading a trace](reading-a-trace.md) covers that.

The next post starts where the message enters: the event and its session.

*Next: [Events and Sessions](events-and-sessions.md).*
