---
title: Companion
description: What a host is made of, how the built-in companion hands each message to one agent or answers it, and how the built-in workflow manager runs, composes and reports on workflows.
date: 2026-12-03
author: imsid
tags:
  - architecture
  - routing
---

# Companion

The companion is a built-in agent that every event to a host starts on. It
reads the message and the conversation so far, then hands the message to one of
the host's agents or answers it itself. An application can post every message
to the same host without naming an agent.

This post covers what a host is made of, how the companion routes, and the
workflow manager, the built-in agent that runs and writes workflows.

## The host

A deployment is one host: the agents and workflows the app registers on the
builder. The host in this post has an analyst that answers questions about a
product's metrics, a researcher that looks things up on the web, and a workflow
that writes a weekly metrics digest:

```python
host = (
    HostBuilder()
    .agent(AnalystAgent())
    .agent(ResearchAgent())
    .workflow(WEEKLY_METRICS)
    .build()
)
```

Each agent describes itself in its spec:

```python
class AnalystAgent(AgentSpec):
    def build_metadata(self) -> AgentMetadata:
        return AgentMetadata(
            display_name="Analyst",
            description="Answers product metrics questions from the analytics replica.",
            capabilities=["signups", "churn", "revenue", "SQL"],
            usage_guidance="Questions about the product's own numbers.",
            examples=["pull last week's churn", "signups by plan for Q3"],
        )
```

Every agent added this way is a member: an agent the companion can route to.
An agent whose metadata sets `companion_visible=False` is still a member, but
the companion leaves it off its list and never picks it. A message reaches it
only by naming it.
The builder adds two agents the app never writes. `workflow-manager` is a
member too; it runs the host's workflows. `companion` routes and is never a
route itself. `enable_evals()` adds its two workflows as members. Its agents,
and Cortex's, are registered without being members.

Each agent runs in its own process, and each of those processes builds the
same host from the app's code. The companion's process reads the member list
from its own copy, so the host and the companion always agree on what can be
routed to. A deploy that changes the agents changes the list for every event
after it.

## The routing call

The companion runs no agent loop and has no tools. For each message it makes
one structured output call:

```python
# src/mash/agents/companion/routing.py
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
```

For this host the choices are `analyst`, `researcher`, `workflow-manager` and
`companion`. The model can only name one of them, so a route always names an
agent the host has. `companion` means the companion answers the message itself,
and `answer` holds the reply. `final` is false when another agent has to work
on this one's result, and `task` is then this agent's part of the message
([below](#several-agents-on-one-message)). Most messages need one agent, so
their route is final.

The call has three parts, in this order:

1. The system prompt: the instructions, the output paragraph, then one entry
   per visible member agent with its display name, description,
   capabilities, usage guidance and examples. The workflow manager's entry
   lists the host's workflows under it, each with its `display_name` and
   `description`. On a host with [Cortex](cortex.md), the app's profile
   comes last, under `APP MEMORY`.
2. The conversation's board, as messages: each entry's message headed with
   `[entry N · author]`, then its reply.
3. The new message.

The system prompt is built from the host's members and the app's profile, so
it is the same for every message in every conversation of the app until a
Cortex build changes the profile. The board only grows: a
turn adds its entry at the end. So each call's input starts with the
previous call's, and the provider's prompt cache covers it. The prefix
otherwise changes once per board summary.

The instructions give the decision in order. A message that continues an
exchange on the board goes to the agent that answered it: if the analyst has
just answered a question about churn and the next message is `break it down by
plan`, the board shows the churn entry with `analyst` as its author, and the
follow-up goes there. A job one of the agents does goes to that agent, judged
by what it can do and the data it works from. A job to do now that no one agent
can do alone goes to the agents that can, in turn. Work that repeats or watches
for something, and anything else about workflows, goes to the workflow manager. Everything else the companion answers: `what can you
do?`, a greeting, a question the board or the app's profile already answers.
When two agents fit
equally well, its answer asks which one.

The companion knows only its prompt, profile included, and the board. It answers only from
them, and when they don't have the answer and no agent fits, it says so and
says what the agents can help with.

Routing quality depends on the metadata. Vague `usage_guidance` produces
vague routes. The analyst's guidance says "the product's own numbers" and the
researcher's says "anything outside the product's data", which keeps the two
apart.

The call runs on the companion's own model, picked like masher's agents from
whichever provider key is set. `COMPANION_AGENT_<PROVIDER>_MODEL` overrides
it.

## Routing to an agent

When the route is an agent, the companion starts that agent's request and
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

`route` also holds whether the choice is `final`, covered under
[Several agents on one message](#several-agents-on-one-message).

Each agent runs in its own process, so starting the request is an HTTP call.
The companion's process posts it to the host's `/h2a` relay with its agent
token. The relay accepts a `conversation` parent only from the companion, only
in the parent request's session, and only for one of the host's member
agents. It copies the parent's app and policy onto the routed request. The
companion cannot reach past the host's members or act for another app or
policy.

The companion's request ends with `routed` in its response metadata, naming the
agent and the request. The host's `EventService` sees it and follows the routed
request to its end. The agent's answer, approval prompts and questions reach
the user on the event's stream directly, with no model call in between, and the
event's outcome is the agent's. The agent's request writes the board entry.

```mermaid
sequenceDiagram
    participant App as application
    participant Host as host (EventService)
    participant Comp as companion process
    participant Relay as host /h2a relay
    participant An as analyst process

    App->>Host: POST .../events
    Host->>Comp: start the companion's request
    Comp->>Comp: read board, one call → analyst
    Comp->>Relay: start routed request (parent: conversation)
    Relay->>An: request, with the parent's app and policy
    Comp-->>Host: end, routed {agent_id, request_id}
    Host->>An: follow the routed request
    An-->>App: frames on the event's stream
```

When the route is `companion`, the companion writes its own board entry, the
message and its answer, and ends with the answer as the event's response.

An event can skip the call. Post it with `agent_id` set to one of the host's
agents and the companion routes it there with no board read and no model
call, with `picked_by` set to `caller`. It covers that one message; the next
one goes through the call again. In the CLI, start a message with `@pilot` to
do the same.

## Several agents on one message

Some messages need more than one agent: `check my email and update my journal`
needs one that reads email, then one that writes the journal. The companion
sends it to the first with `final` false, and that agent's result comes back:

```json
{"route": "inbox", "task": "Find the emails that matter", "final": false, "answer": ""}
{"route": "journal", "task": "Add the emails in entry 4", "final": true, "answer": ""}
```

It decides again after each result: another agent, or its own answer when
nothing is left to do, a step failed, or a step found nothing to go on with.
The loop ends with a final route, whose reply is the event's response, or with
an answer. An app's own `decide` returns the same with `Route`:

```python
async def decide(self, ctx: DecideContext) -> Route | Answer:
    if not ctx.steps:
        return Route("inbox", task="Find the emails that matter", final=False)
    return Route("journal", task=f"Add the emails in entry {ctx.steps[-1].entry}")
```

No request waits for another. Each decision is a request that ends once it has
handed off, and the host starts the next one when the agent's request ends:

    companion → inbox → companion → journal → reply

Every request's id is derived from the first companion request's, so a
restarted host reads the chain back and goes on without starting a step twice.
Each request and each board entry carries that first id as `root_request_id`,
which is how the companion tells the steps of the open message from finished
conversation. The runtime puts those steps after the user's message:

```
check my email and update my journal

Steps so far:
1. inbox (entry 4), task: Find the emails that matter
Result: Three emails: Dana moved the review to Friday, ...

Decide the next step.
```

An agent gets the message and the steps too, then `Your part:` and its task. The
user's words stay unchanged, and an agent that has the whole message gets no
task.

- **A step that fails** goes back to the companion with its error. A final
  route that fails fails the event.
- **A cancel** stops whichever request is running, and no decision follows.
- **Other messages** in the session wait for the whole loop.
- **The limit** is `max_agent_runs()`, 8 by default. After that many agents the
  only route is `companion`.
- **Structured output** comes from one agent, so its route is always final.

On the event's stream, an agent's end in the middle of the loop is
`agent.completed` or `agent.error`. One `request.completed` still ends the
stream.

## The workflow manager

`workflow-manager` is a normal agent with three tools:

- `manage_workflow`: run a registered workflow, once or on a cron schedule;
  list the conversation's runs and schedules; pause, resume, edit or cancel a
  schedule; cancel a run.
- `compose_workflow`: write a workflow from the host's agents, its registered
  code steps and short sandbox programs, and run it once or on a schedule.
- `AskUser`, for input it can't take from the message or the board.

Its system prompt lists the host's workflows with their input schemas, and
the host's agents and code steps for composing. Like the companion's, it is
built from the host once per process.

When a user writes `run the weekly metrics digest`, the companion routes the
message to the manager. The workflow needs a `week_start`. If the board doesn't
have one, the manager asks the user for it with `AskUser`. Then it calls
`manage_workflow` with `run` and the input. The tool starts the run through the
relay under the event's app and policy, with the event's session as the run's
origin, and returns at once with the run's id. The manager's reply says the run
started and with which input, and that reply is its board entry. The run's
steps never read or write the board.

When a user asks for something no registered workflow does, such as checking a
competitor's price every hour today, the manager calls `compose_workflow`: up
to six steps, a workflow input, and a schedule as a 5-field `cron` in UTC, an
optional `until_in_seconds`, and `run_now`. The tool checks the cron and the
definition with `validate_definition`, against the host's agents and code
steps, before anything starts, and the relay checks both again. A refused
workflow comes back as the tool's error, with the reason, and the manager fixes
it and calls again.
[Workflows](workflows-as-step-pipelines.md#composed-workflows) covers what a
composed run looks like.

Only the manager has workflow tools, and the relay's workflow routes refuse
every other caller. A question about the conversation's runs, or a change to
one of its schedules, goes through the companion to the manager like any
other message.

## Run reports

A run the manager started reports back to the conversation with an exit event
when it ends. A schedule's run reports when its last step says `notify: true`
or it fails, and the schedule reports once when it ends. The event's `source`
is `workflow`. The companion makes no call for it: it hands it to the workflow
manager with `picked_by` set to `workflow`.

The manager's turn starts from the exit line, `Workflow 'weekly-metrics' run
... ended: completed. Output: ...`, with the board before it, which holds the
user's request and the manager's start entry. It reads the full output with
`manage_workflow` when the line cuts it short, and replies with what the run
found, or why it failed or was cancelled. Its entry is labelled `workflow
exit`. A run's result never reaches an app agent as a user message. If the user
replies to the report, that is a normal event, and it routes with the report on
the board.

## Recovery

Each model call `decide` makes is its own step, with the kind, provider and
model of the call and its usage, so a decision call counts as decision tokens
and an LLM call doesn't. The decision is recorded as an event with the dedupe
key `route.completed`. A companion request recovered after a crash reads its
choice back and makes no second call. The routed request's id is a UUID5 of
the companion's request id:

```python
# src/mash/runtime/engine/route.py
def routed_request_id(request_id: str) -> str:
    """The id of the agent request the companion's ``request_id`` routes to."""
    return str(uuid.uuid5(ROUTE_NAMESPACE, f"{request_id}:route"))
```

Resubmitting it returns the request already started, so a crash between
starting the analyst's request and ending the companion's starts nothing
twice. The manager's runs and schedules start under a dedup key made from its
request id, the model step and the call's arguments, so a recovered manager
request that makes the same call gets back the run it started. Cancelling the
event cancels the companion's request, or the request it routed to once there
is one.

## Your own companion

Every host gets the companion above unless the app gives it another. An app's
companion is a `CompanionSpec` subclass:

```python
class FrontDesk(CompanionSpec):
    def instructions(self) -> str:
        return "You are the front desk for the data team. ..."

    def compaction_prompt(self) -> str:
        return "Summarize the thread for the analyst and the researcher. ..."

    async def decide(self, ctx: DecideContext) -> Route | Answer:
        if ctx.message.lower().startswith("sql:"):
            return Route("analyst")
        return await super().decide(ctx)

host = HostBuilder().agent(AnalystAgent()).agent(ResearchAgent()).companion(FrontDesk()).build()
```

`instructions()` replaces the first part of the system prompt. The output
paragraph, the agent list and the app's profile after it are the runtime's:
the list comes from each agent's metadata, and the output paragraph matches the
`{route, task, final, answer}`
schema. `decide` gets the message, the board as messages, the system prompt,
the routes and the companion's model, and returns a `Route` to one of
`ctx.routes` or an `Answer`. The runtime records each call `decide` makes
through `ctx.llm` or `ctx.decider` as its own step, with that call's model
and usage. The default is the one structured output call.
`build_llm()` and `build_agent_config()` pick the model and the board's
compaction threshold, as on any spec. `compaction_prompt()` is the board
summary's system prompt. `max_agent_runs()` limits the agents one message may
take.

A companion can route with a decision model instead of its LLM. A decision
model, such as Gemini Decision, takes typed questions and returns a
probability for each answer, with no text:

```python
class FastDesk(CompanionSpec):
    def build_decider(self) -> DecisionProvider:
        return GeminiDecisionProvider(model="gemini-decision-2")

    def decision_board_messages(self) -> int:
        return 10
```

The default `decide` then asks two questions, which route the message takes and
whether that route is final, over the board's last 10 entries and the new message, without the app's
profile. Each agent's option is
described by its entry from the system prompt, and `companion` is one of the
options. An agent route hands off with no LLM call. When `companion` wins,
the reply is the last agent's, or when none has worked on the message a fixed
one that lists the agents and how to name one. The
decision records each route's probability. The companion's LLM still writes
the board's summaries.

The rest stays the runtime's. The companion has no tools, and the build
refuses one with tools, runtime tools, a sandbox or MCP servers. A message
that names an agent and a run's exit event skip `decide`. The workflow
manager is always listed. The decision is recorded on `route.completed` as
before, so a recovered request doesn't call `decide` again, and a route
outside `ctx.routes` fails the request.

## Where agents meet

A workflow's agent step runs on its agent directly, without the companion, and
the routed request is the only path from the companion into an agent. Each
agent in the host is a separate process with its own model, tools and sandbox
folder, and none of them calls another. What they share is the conversation:
agents that answer in the same session read what the others said, from the
[shared board](shared-board.md).
