# Runtime

`src/mash/runtime` turns an [`AgentSpec`](./spec.py) into a hosted, request-driven agent runtime.

This package exists to do three jobs cleanly:

- run one agent instance as an addressable service
- preserve request progress as an append-only runtime event log
- delegate request execution to a durable workflow engine

The core design goal is to keep **event sourcing** and **runtime durability** separate.

- **Event sourcing** answers: "What happened during this request, in what order, and how do we replay it?"
- **Runtime durability** answers: "How does work continue safely across retries, restarts, and workflow boundaries?"

Those are related concerns, but they are not the same concern. The package is organized so developers can reason about each boundary independently.

## Public Surface

Import the public API from `mash.runtime`:

- `AgentSpec`: build contract for one agent
- `DecisionAgentSpec`: base class of an agent that answers with a decision
  model instead of an LLM (see Decision agents)
- `AgentRuntime`: per-agent execution core
- `AgentServer`: per-agent HTTP/SSE adapter; `token=` requires a bearer token on every route but `/health`
- `Host`: the deployed agents and workflows, and the unit of deploy; every event starts on the built-in `companion`, which routes it to one of the host's member agents (the built-in `workflow-manager` among them) or answers it
- `HostBuilder`: host construction API
- `AgentClient`: client for one addressable runtime
- `AgentMetadata`: an agent's self-description, returned by its spec's `build_metadata()`; `examples` go under the agent in the companion's prompt, and `companion_visible=False` keeps a member off the companion's list

Everything else under `src/mash/runtime` is internal implementation detail unless a test is explicitly targeting internals.

Workflow task `AgentSpec` objects passed through `HostBuilder.workflow(...)` are
registered as workflow-only runtimes. They can be targeted by `mash.workflows`
tasks but are hidden from public agent listings and never routed to.

Related READMEs:

- [`src/mash/workflows/README.md`](../workflows/README.md) — workflow layer,
  including step pipelines and per-step structured output.
- [`src/mash/skills/README.md`](../skills/README.md) — agent skills, including
  runtime registration.
- [`src/mash/core/llm/README.md`](../core/llm/README.md) — how provider
  adapters translate a structured-output schema into their native shape.

## Architecture

The runtime is intentionally split into four layers:

1. **Runtime core**
   - `service.py`
   - owns `AgentRuntime`
   - owns runtime state, lifecycle, request bookkeeping, and public runtime operations

2. **Event sourcing**
   - `events/types.py`
   - `events/protocol.py`
   - `events/store/` (Postgres backend; schema lives in the shared `mash/storage/migrations/` baseline)
   - defines the append-only runtime event model and the store interface used for replay/streaming

3. **Request durability**
   - `engine/engine.py`
   - `engine/loop.py`
   - `engine/steps.py`
   - runs each request as a loop whose only record is the event log

4. **Supporting internal helpers**
   - `factory.py`
   - `context.py`
   - `requests.py`
   - `turns.py`
   - these are internal modules used by the runtime core and workflow code; they are not alternate public surfaces

## Request Flow

At a high level, a Mash request flows through the host API, into an agent
runtime, through the durable request engine, and back out as replayable runtime
events:

```mermaid
sequenceDiagram
    participant User
    participant API as mash.api
    participant Host
    participant Client as AgentClient
    participant Server as AgentServer
    participant Runtime as AgentRuntime
    participant Events as RuntimeStore
    participant Engine as RequestEngine
    participant Agent as mash.core.Agent
    participant Memory as Memory Store

    User->>API: POST /api/v1/sessions/{session_id}/events
    API->>Host: EventService dequeues, get_client("companion")
    Host-->>API: AgentClient
    API->>Client: post_request(...) / stream(...)
    Client->>Server: HTTP request + SSE stream
    Server->>Runtime: submit_request(...) / stream_request_events(...)
    Runtime->>Events: append request.accepted
    Runtime->>Engine: start_request(...)
    Engine->>Agent: think (plan step)
    Agent-->>Engine: action + tool calls

    opt interaction needed (approval, AskUser or browser_handoff)
        Engine->>Events: append request.interaction.create
        Events-->>Server: SSE request.interaction.create
        Server-->>Client: SSE request.interaction.create
        Client-->>API: interaction event
        API-->>User: prompt for input
        User->>API: POST .../interaction {interaction_id, response}
        API->>Client: post_interaction(...)
        Client->>Server: POST .../interaction
        Server->>Engine: answer_interaction(...)
        Engine->>Events: append request.interaction.ack
        Engine->>Engine: wake the waiting loop
    end

    Engine->>Agent: act (execute tools) -> observe
    Agent-->>Engine: response + trace + token usage
    Engine->>Memory: append_entry(...)
    Engine->>Events: append request.started / agent.trace / request.completed
    Runtime-->>Server: replay persisted events
    Server-->>Client: SSE runtime events
    Client-->>API: streamed runtime events
    API-->>User: SSE / final payload
```

## Event Sourcing vs Durability

### Event Sourcing

Event sourcing in this package means every request is represented as an ordered stream of `RuntimeEvent` records.

The event log is used for:

- SSE replay
- request status reconstruction
- user-visible lifecycle streaming
- inspection/debugging of runtime progress

The event sourcing interface is:

- [`events/types.py`](./events/types.py)
  - `RuntimeEventType`
  - `RuntimeEvent`
- [`events/protocol.py`](./events/protocol.py)
  - `RuntimeStore` protocol
- [`events/store/`](./events/store/)
  - `PostgresRuntimeStore` implementation
  - `store/postgres/loaders.py` — all read/write query functions
  - schema migrations live in the shared [`mash/storage/migrations/`](../storage/migrations/) baseline

The `RuntimeStore` boundary is intentionally small:

- `append_event(...)`
- `list_events(...)`
- `list_request_events(...)`
- `has_request(...)`
- `is_request_terminal(...)`
- `get_request_lifecycle(...)`
- `read_request_stream(...)`
- `get_latest_trace(...)`
- `list_recent_traces(...)`
- `append_feedback(...)`
- `list_feedback(...)`

This is the replay/observation boundary. It should not know how a request is executed internally. It only records what happened.

A request's lifecycle state is one such record, not an inference: the events that move a request between states carry a `lifecycle` marker, and the store projects it onto a `runtime_request` row in the same transaction as the event. `read_request_stream(...)` is what the streaming path uses — it returns a request's new events and its terminality together, with terminality scoped to the events it just returned, so a caller that stops on `done` has necessarily been handed the terminal event. The row also records the request's `agent_id`, `app_id` and `policy_id` from its accepted event; the host's `/h2a` relay reads them to check a routed request's parent and copy its app and policy. The accepted event also writes `session_id`, `started_by` (`user`, or `companion` for a request it routed), `started_at` and `parent_request_id`. `list_session_requests(...)` and `list_child_requests(...)` read them. The table is a projection of the log, written in the same transaction as each lifecycle event. The feedback pair is the one part written by a person rather than the engine: `/feedback` in the REPL appends a `runtime_feedback` row with the host, agent, session, and request id, and `GET /api/v1/feedback` reads it back for app developers.

### Runtime Durability

Durability in this package means an accepted request survives its process.
Each request runs as a loop that keeps its state in memory and appends each
step's output as events; a restarted process rebuilds each running request's
state from its events and continues it. See
[`engine/README.md`](./engine/README.md).

- [`engine/engine.py`](./engine/engine.py)
  - `RequestEngine`: `open()` (recovers), `close()`, `start_request(...)`,
    `continue_request(...)`, `get_request_status(...)`, `cancel_request(...)`,
    `answer_interaction(...)`
- [`engine/loop.py`](./engine/loop.py)
  - `RequestRun`: one request's loop
- [`engine/steps.py`](./engine/steps.py)
  - the steps the loop runs

This is the execution and durability boundary. It does not replace the runtime event log.

## Runtime Responsibilities

[`service.py`](./service.py) is the center of the package.

`AgentRuntime` is responsible for:

- owning one agent definition and its configured dependencies
- exposing the public runtime operations used by server/host layers
- coordinating the memory store, runtime event store, and request engine
- wiring the companion's host access and MCP-backed remote tools

`AgentRuntime` intentionally does **not** own:

- in-process request shadow state
- per-session locks or local concurrency controls
- runtime loop binding
- in-memory SSE wakeup queues

`AgentRuntime` is **not** where all implementation logic lives. The goal is:

- `service.py` owns the public runtime surface and mutable state
- helper modules implement focused internal logic
- workflow code can call focused helper modules directly when that is clearer than routing everything back through `AgentRuntime`

Direct runtime usage is explicit:

- hosted paths (`AgentServer`, `Host`) call `open()` during startup
- direct callers should `await runtime.open()` before submitting or streaming requests

## Stores

The runtime keeps two different stores on purpose.

### `memory_store`

Provisioned by the caller and injected into `AgentRuntime` as a required
constructor parameter. The default factory is `AgentSpec.build_memory_store()`.

This store owns conversation-oriented state:

- saved turns, numbered per session (`seq`): a conversation's board
- signals
- summaries: the board's, and an agent's own session's checkpoints
- logs and search-oriented memory data

This is the store used for conversation history and long-lived agent memory behavior.
It requires `MASH_DATABASE_URL` to be set. `build_memory_store()` raises
`RuntimeError` if the variable is absent; override the method to supply
a custom store implementation.

Signal definitions are runtime-owned metadata, not persisted rows. Hosted
runtimes expose those definitions from the same collector used during terminal
signal collection so session-signal readers see the exact built-in signal set
the runtime computes.

### `runtime_store`

Provisioned by the caller and injected into `AgentRuntime` as a required
constructor parameter. The standard implementation is `PostgresRuntimeStore`.

This store owns request-oriented state:

- accepted request records
- progress events
- started/completed/failed state
- replayable event streams for API clients

This is intentionally append-only and request-scoped.

### Store lifecycle and sharing

`AgentRuntime` does not create or close its stores; callers own that
lifecycle.

- **`AgentServer`** (in each agent process) creates its stores in
  `from_spec()` and closes them in its lifespan shutdown, after the runtime
  shuts down. Each agent process holds its own Postgres connections, at most
  `MASH_DB_POOL_MAX_SIZE` (default 10) in one pool its stores share.

- **`Host`** (in the host process) opens one shared `PostgresRuntimeStore`, one shared
  `PostgresStore` and one `WorkflowStore` for the host's own reads: traces,
  telemetry, sessions, feedback, and workflow runs. It also opens the
  `PolicyStore` and the `EventStore` (`mash.policies`, `mash.sessions`) for
  the policies, sessions and events tables. It runs no agent runtimes.
  Session reads cover agents that use the default `build_memory_store()`; an
  agent that overrides it keeps its store in its own process only.
  At startup it runs `SHOW max_connections` and logs a warning when the host
  and its agent processes, each with a full pool, could open more.

## File and Module Guide

### Root modules

- [`service.py`](./service.py)
  - `AgentRuntime`
  - runtime lifecycle, owned state, public runtime API
  - includes session history reads, session signal reads, and signal definition reads

- [`factory.py`](./factory.py)
  - builds/configures the in-process `Agent`: `build_base_agent` once per
    runtime (the spec's tools, skills and LLM, then the sandbox, browser and
    MCP tools), and `build_turn_agent` for each step, a cheap agent over a copy
    of the base registry plus the tools bound to the request (conversation
    tools, `search_cortex`, for a request the companion routed
    `read_board` and `search_board`, and for the workflow manager
    `manage_workflow` and `compose_workflow`). A request a workflow step started runs
    in auto mode: its turn agent drops every approval-gated tool, `AskUser`
    and `browser_handoff`, since nobody watches a run. Tools shut down once,
    with the runtime
  - runtime tool wiring
  - MCP tool wiring
  - web search tool wiring (reuses the MCP manager, registers plain tool names)

- [`context.py`](./context.py)
  - board loading for a request the companion routed: the latest board
    summary and every entry after it, each labelled with its number and
    author (`build_board_context`); the context load records the position
    read, and recovery rebuilds from it
  - the board's summary (`compact_session`): `auto` when the last entry's
    `board_tokens` reached the companion's `compaction_token_threshold`, which
    the host asks for after each turn ends; `manual` for `/compact`. The
    summary's model call is recorded as a `chat.end` in the summary's trace
  - the context of any other request (`build_request_context`): its system
    prompt and message, with no history; only the companion compacts
  - context serialization/deserialization
  - action/result payload conversion; a tool result over
    `tool_result_context_chars` that the request saved to its sandbox
    (`saved_to` in its metadata) enters the context as a note naming the file

- [`transcript.py`](./transcript.py)
  - `render_messages(messages)`: messages as plain text, for the summary of an
    agent's own session

- [`requests.py`](./requests.py)
  - request submission helpers
  - polling-based event streaming helpers
  - runtime-event append and public event shaping

- [`turns.py`](./turns.py)
  - one-turn execution helpers
  - think/tool-call execution
  - signal collection
  - turn persistence

- [`server.py`](./server.py)
  - per-agent HTTP/SSE surface

- [`client.py`](./client.py)
  - `AgentClient`: the H2A HTTP client for request submission, event streaming, interaction delivery, and control operations; `AgentUnavailableError` when the agent's server can't be reached. Event streams use an httpx client of their own with no connection cap and no read timeout; the other calls share a second client capped at 50 connections, so open streams never hold up a submit, a cancel or an answer

- [`agent_process.py`](./agent_process.py)
  - `build_agent_server(host, agent_id, token=, host_api_url=, sandbox_tools=)`: the `AgentServer` behind `mash agent serve`; with `sandbox_tools` (the host sets `MASH_SANDBOX_ENABLED=1` when it has sandboxes) every turn agent gets `run_code` and `edit_file`, plus `sandbox_put` and `sandbox_get` when the spec's `sandbox_file_roots()` names folders (`mash.tools.sandbox`), and a spec with its own tool of one of those names fails to start. With `browser_tools` (the host sets `MASH_BROWSER_ENABLED=1` when it has browsers) an agent whose spec lists `browser_sites()` also gets the browser tools (`mash.tools.browser`), and the engine turns its `browser_handoff` calls into `browser` interactions; the app mints a live-view link for one on the event. The request's policy snapshot narrows both sets: `"sandbox": false` drops the sandbox tools with `browser_save` and `browser_upload`, and `browser_sites` is intersected with the spec's. A request with a sandbox also gets the worklist tools (`mash.tools.worklist`), and `context.load` adds the worklist prompt line after the agent's own prompt; the engine fills a tool call's `$worklist` references in before `chat.end`. When the host enables Cortex the runtime gets a `CortexReader` (`runtime.enable_cortex`): each request gets its app's profile block in `context.load` and `search_cortex`
  - `HostRelay`: the runtime's host access in an agent process; the companion's clients for the host's agents, and its workflow client, point at the host's `/h2a` relay, `members()` reads the host's member agents and workflows, and `get_workflow` reads a workflow's spec, both from the host the process built
  - `stop_with_parent()`: an agent process shuts down when the host whose pid is in `MASH_PARENT_PID` exits

- [`sessions.py`](./sessions.py)
  - session reads over the memory store and event log, shared by the runtime and the host

- [`spec.py`](./spec.py)
  - `AgentSpec` contract

- [`errors.py`](./errors.py)
  - runtime-facing error classification helpers
  - `classify_error(...)`: pattern-matches errors into retryable/terminal categories
  - `is_retryable(...)`: boolean helper, defaults unknown errors to retryable
  - `retry_transient(...)`: async retry with exponential backoff for transient errors

### `engine/`

- [`engine/engine.py`](./engine/engine.py)
  - `RequestEngine`: starts, recovers, cancels and continues requests, stores interaction answers; works on at most `MASH_AGENT_MAX_RUNNING` requests at once (default 32), and a request gives its slot back while it waits on an interaction

- [`engine/loop.py`](./engine/loop.py)
  - `RequestRun`: the request loop; on the companion it runs the route
    instead, and on a decision agent the decision request

- [`engine/decision.py`](./engine/decision.py)
  - a decision agent's request: the board, the spec's decision request, the
    one decision call, and the reply

- [`engine/route.py`](./engine/route.py)
  - the companion's request: the named-agent and exit-event handoffs, the
    one structured output call, and the handoff or answer it leads to

- [`engine/steps.py`](./engine/steps.py)
  - the loop's steps
  - interaction event emission helpers (`emit_interaction_create`, `emit_interaction_ack`)

### `events/`

- [`events/types.py`](./events/types.py)
  - runtime event schema and the event set: each name is the span it bounds
    (`invoke_agent.start`/`.end`, `chat.start`/`.delta`/`.end`, `execute_tool.start`/`.end`,
    `mash.context_load.*`, `mash.step.end`, `mash.interaction.*`)
  - every `.end` carries `status` (`ok`, `error`, `cancelled`); OpenTelemetry attributes
    live under `payload["attributes"]` with their GenAI convention names

- [`events/store.py`](./events/store.py)
  - event store protocol and Postgres implementation

- [`../otel/projection.py`](../otel/projection.py)
  - the OpenTelemetry projection: `project_request(events)` pairs each
    start with its end and returns spans and log records with GenAI names and
    attributes; the admin UI reads it and the exporter sends it
  - open spans come back with `end_time` None, so running requests show

- [`events/analysis.py`](./events/analysis.py)
  - deterministic trace analysis over the projection
  - `analyze_projection(projection)` computes timing breakdown, token aggregation, per-tool stats, per-step breakdown, and slowest operations
  - `TraceAnalysis` includes: timing (cold start, context load, chat, tool, idle), token counts, tool stats and step breakdown
  - all computation is pure: no DB access, no LLM inference

### `host/`

- `host/host.py`
  - `Host`
  - `host_id`: from `MASH_HOST_ID` in an agent process, else new per build. `start()` records it process-wide (`mash.logging.set_host_id`), and every runtime event, session row, feedback record and eval written there carries it. Nothing looks a session up by it
  - agent registrations (each a member or not), member workflows, one `AgentClient` per agent (from the configured `AgentProvider` at `start()`), and the `SandboxManager` when the host has sandboxes. The host runs no agent runtimes
  - `members()`, `member_agent_ids()`, `member_workflow_ids()`, `describe()`: what the companion routes among
  - the `EventService` (`mash.sessions.service`), started by `start_events()` once workflow recovery has run. It takes new events, dequeues each session's oldest queued event onto the companion with `submit_request(..., request_id=, policy=)`, and keeps one watcher per started event that follows the companion's request, then the request it routed to, and copies the outcome onto the event. On start it watches every started event and dequeues every session with queued events
  - `cancel_with_children(agent_id, request_id)`: cancels a request and its running children: the request the companion routed to. A companion request that has handed its message off ends with `routed` instead

- `host/builder.py`
  - `HostBuilder`

- `host/types.py`
  - agent registration records, `MASH_HOST_ID`, and bootstrap session ids

- `host/directory.py`
  - `AgentMetadata` and the `HostAccess` protocol
  - the request-context block (`append_context_block`)

- `host/tokens.py`
  - per-agent tokens: HMAC of the agent id under `MASH_HOST_SECRET`, checked by deriving again

- `host/processes.py`
  - `AgentProcessProvider.ensure(agent_id)`: spawns `mash agent serve --host-app <app> --agent <id> --host 127.0.0.1 --port <port> --reuse-port` with the host's environment, less `MASH_HOST_SECRET` and `MASH_API_KEY`, plus `MASH_AGENT_TOKEN`, `MASH_HOST_API_URL`, `MASH_SANDBOX_ENABLED` and `MASH_PARENT_PID`, then waits until `/health` names that agent
  - the host holds each agent's port with a bound socket that never listens, and the child binds beside it with `SO_REUSEPORT`, so no two agents get the same port
  - the child's output goes to the host's stderr, one line at a time, prefixed `[<agent_id>]`
  - a child that exits restarts on the same port, with backoff from 1 to 30 seconds; while it is down its routes return `503 AGENT_UNAVAILABLE`
  - at most 4 agents start at once; one that exits or misses the health limit (120 seconds) on its first start is `unavailable` and tried again like one that exits later, and the host starts without it
  - `stop(agent_id)` and `close()` send SIGTERM, then SIGKILL after `stop_timeout`; `status(agent_id)` is `starting`, `running` or `unavailable`

## Request Lifecycle

At a high level, one request flows like this:

1. `AgentServer` receives a request and calls `AgentRuntime.submit_request(...)`.
2. `AgentRuntime` validates the required session id and appends `request.accepted`.
   A caller-supplied `request_id` that already exists for the agent returns the
   existing accepted payload instead (`AgentServer` answers `200`, not `202`).
   A `parent` object (`kind: "conversation"` or `"workflow"`) is mapped onto
   the request metadata keys the engine reads (`parent`, `route`,
   `workflow_id`, `workflow_run_id`, `task_id`). The submit's `app_id`,
   `policy_id` and policy snapshot go into the request metadata, and a
   `conversation` parent's `started_by` and `parent_request_id` into the
   accepted event's payload.
3. `AgentRuntime` delegates execution start to the configured `RequestEngine`.
4. The request engine runs the loop in `engine/loop.py` over the steps in `engine/steps.py`; each step appends its output as events.
5. Those steps load/build context, run think/tool phases, persist turns, and append `RuntimeEvent`s.
6. API clients stream those events from `runtime_store` through SSE replay in `server.py`; an append wakes the stream in memory.
7. Terminal state is represented by `request.completed` or `request.error`.

The key point is:

- **workflow durability executes the request**
- **event sourcing records the request**

Neither layer should absorb the other's responsibility.

## Structured Output

Requests can carry a JSON schema (or a Pydantic model) describing the shape
the agent's final response should match. After the agent produces its normal
free-text answer, the runtime makes a second LLM call —
[`finalize_structured_output`](./engine/steps.py) — that asks the model to
"produce the requested structured output for the preceding completed
assistant response. Preserve the answer's facts and do not add new
information." The returned JSON is attached to the response as
`structured_output` alongside the existing `text`, and persisted on the turn
by [`persist_completed_turn`](./engine/steps.py).

### Usage

Pydantic model:

```python
from pydantic import BaseModel

class ChangelogOutput(BaseModel):
    title: str
    commits_scanned: int

response = await runtime.submit_request(
    message="summarize recent commits",
    session_id="s1",
    structured_output=ChangelogOutput,
)
```

JSON schema dict:

```python
response = await runtime.submit_request(
    message="summarize recent commits",
    session_id="s1",
    structured_output={
        "title": "ChangelogOutput",
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "commits_scanned": {"type": "integer"},
        },
        "required": ["title", "commits_scanned"],
        "additionalProperties": False,
    },
)
```

Both paths go through
[`serialize_structured_output`](./structured_output.py); Pydantic models are
converted via `model_json_schema()`, dicts are passed through unchanged.
Anything else raises `TypeError`.

### Response shape

The structured payload appears alongside `text`:

```json
{
  "response": {
    "text": "I scanned the last five commits.",
    "structured_output": {"title": "Changelog", "commits_scanned": 5}
  }
}
```

### HTTP API

An event (`POST /api/v1/sessions/{session_id}/events`) accepts an optional
`structured_output` field, which the companion passes to the routed request as its schema. It
must be a JSON-schema dict; Pydantic models are serialized client-side by
[`src/mash/cli/client.py`](../cli/client.py) before being sent.

```bash
curl -X POST http://127.0.0.1:8000/api/v1/sessions/s1/events \
  -H "Authorization: Bearer $MASH_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "event_id": "e-1",
    "app_id": "my-app",
    "policy_id": "dev",
    "message": "summarize recent commits",
    "structured_output": {
      "title": "ChangelogOutput",
      "type": "object",
      "properties": {
        "title": {"type": "string"},
        "commits_scanned": {"type": "integer"}
      },
      "required": ["title", "commits_scanned"],
      "additionalProperties": false
    }
  }'
```

An invalid `structured_output` payload returns `400
INVALID_STRUCTURED_OUTPUT`, and the event's `response` carries the
`structured_output` the request returned.

### Per-task structured output

`WorkflowSpec` tasks can attach their own per-task schema. See
[`src/mash/workflows/README.md`](../workflows/README.md) (Per-Task Structured
Output) for the workflow-level usage and how task state derives from the
returned JSON.

## Interactions

Interactions allow an agent to pause mid-execution and request information or approval from the host before continuing. This supports human-in-the-loop workflows where tool execution requires explicit user consent, or the agent needs clarification.

### Interaction Types

| Type | Schema | Response shape |
|------|--------|----------------|
| `approval` | `{ "type": "enum", "options": ["approve", "deny", "skip"] }` | One of the enum values |
| `info` | `{ "type": "text" }` | Free-form string |
| `choice` | `{ "type": "multi_select", "options": [...] }` | Array of selected options |

### How Interactions Work

1. During the request loop, after `plan_request_step`, if the action payload contains an `interaction` field, the loop opens an interaction.
2. The loop emits a `mash.interaction.start` event (visible on SSE as `request.interaction.create`) under an id derived from the interaction's place in the request; its deadline is the stored open time plus its `timeout_seconds`.
3. The loop waits in process until the deadline: the interaction type's
   timeout, capped by the policy's `wait_max_seconds`. A browser handoff has
   no timeout of its own and waits for the cap; with no cap it waits until
   answered or cancelled.
4. The app answers on the event; the host forwards the answer via `post_interaction` on the client. The agent's server appends it as `mash.interaction.end` and wakes the loop.
5. The loop reads the answer and continues to tool execution.

### Durability

An interaction's answer is its `mash.interaction.end` event. If the process restarts while a request waits, the recovered loop derives the same id, finds the interaction, reads the answer from the log if one arrived, and otherwise waits out the rest of the deadline. An answer to an interaction that is already closed returns `409 INTERACTION_CLOSED`, and an answer its `schema` does not allow returns `400 INVALID_RESPONSE` and leaves it open. An approval runs its tools only on `"approve"`.

### Timeout Defaults

If no response arrives within `timeout_seconds`:
- `approval` → defaults to `"deny"`
- `info` → defaults to `""`
- `choice` → defaults to `[]`

### Interaction ids

An interaction's id is derived, not random: `itr_` and 12 hex characters of a
UUID5 of `{request_id}:{step}`, where the step names the interaction's place in
the loop (`interaction.open.{loop}.{attempt}` for the approval gate,
`ask_user.{call}.open.{loop}.{attempt}`, `browser.handoff.{call}.open.{loop}.{attempt}`).
A recovered request opens the same id, and the create event is deduped on it.

### Client Operation

`AgentClient.post_interaction(request_id, *, interaction_id, response)` POSTs to `/agent/{agent_id}/request/{request_id}/interaction`; the agent's server stores the response and wakes the request.

## Companion and board

Every request to a host starts on the companion. Its request runs no agent
loop and has no tools (`engine/route.py`):

1. An event posted with an `agent_id` carries `route_to` in its request
   metadata: the companion hands the message to that agent (step 4) with
   `picked_by` `caller`, with no board read and no model call.
2. A workflow run's or schedule's exit event (`source` `workflow`) goes to the
   workflow manager the same way, with `picked_by` `workflow`. The manager
   reports on it.
3. Any other message: the companion records the board position it read on
   `mash.context_load.end` and calls its spec's `decide`, by default one
   structured output call. Its system prompt is built from the spec's
   `instructions()` and the host's members: the instructions, the output
   paragraph, then each visible member agent's metadata with its examples,
   with the host's workflows listed under the workflow manager. It is the same for every request on the host, and the board,
   given as messages after it, only grows between summaries, so the call's
   prefix stays cached. The decision is recorded as `{"route", "answer"}`:
   `route` is a visible member agent id or `companion`. A companion whose
   spec has a decider (`build_decider()`) makes a decision call instead: one
   `Choice` named `route` over the same routes, each option described by the
   agent's block from the system prompt, read over the board's latest summary
   and last `decision_board_messages()` entries and the new message. The
   decision then also records each route's `probabilities`.
4. An agent id: it submits that agent's request through `/h2a` in its own
   session, with the message unchanged, an id from
   `routed_request_id(request_id)` and a parent of kind `conversation` whose
   `route` (`choice`, `picked_by` `companion`) lands in the entry's metadata.
   It ends with `routed` (`agent_id`, `request_id`, `picked_by`) in its
   response metadata.
5. `companion`: the companion writes its own board entry (the message and
   the answer) and ends with the answer as its text. With a decider, the
   answer is a fixed reply that lists the visible agents and how to name one.

Each model call `decide` makes through `ctx.llm` or `ctx.decider` is its own
step: `chat.start`/`chat.end` at the call's loop index, with the kind,
provider and model of that call and its usage, closed by `mash.step.end`. The
decision is recorded on the last step's `mash.step.end` with the dedupe key
`route.completed` (loop index 0 when `decide` made no call), and the
routed request's id comes from the companion's, so a recovered request makes
no second call and starts no second request. The board is compacted after a
turn ends (`EventService`): once the last entry's `board_tokens` reaches the
companion's `compaction_token_threshold` (100k), the companion's model writes
a summary entry with the spec's `compaction_prompt()`. It does so with a
decider too: the host still needs an LLM key for summaries.

The workflow manager (`mash.agents.workflow_manager`) is a member agent on
every host. It runs the normal request loop with `manage_workflow` (run a
registered workflow once or on a schedule; list, pause, resume, edit or cancel
the conversation's runs and schedules), `compose_workflow` and `AskUser`. Only
it has workflow tools, and only it may call the `/h2a` workflow routes.

A routed request reads the board at context load: the latest summary entry and
every entry after it, as user and assistant messages, the user message headed
`[entry N · author]`. It gets `read_board` and `search_board` over its session
and never compacts on its own. At commit it appends its entry with `tokens` set
to its context size; a failed one appends the failure marker. Its reply,
approvals and questions reach the user through the event: `EventService`
follows the routed request after the companion's, numbering its frames on
from the companion's end seq.

## Decision agents

A spec whose `build_decider()` returns a `DecisionProvider`
(`mash.core.llm.decisions`) answers with a decision model and calls no LLM.
`DecisionAgentSpec` is its base class: it has no tools, skills, sandbox or
MCP servers, and a `build_llm()` that is never called. A subclass writes
`get_agent_id()`, `build_metadata()`, `build_decider()` and
`build_decision_request(message, board)`, and may set
`decision_board_messages()`.

It is a member like any other: the companion routes to it from its metadata,
and `@agent` reaches it. Each request (`engine/decision.py`):

1. reads the board, for a request the companion routed, and records the
   position read on `mash.context_load.end`; keeps the latest summary and the
   last `decision_board_messages()` entries (`None`, the default, keeps all).
2. calls `build_decision_request(message, board)`: plain code that returns
   the `DecisionRequest`.
3. sends it to the decider and records the response on `chat.end` with dedupe
   key `decision.completed`: its `to_dict()` and the text `render_answers`
   makes from it, a Markdown list with one item per question.
4. saves the turn and completes with that text, and the response's
   `to_dict()` as `structured_output`.

A recovered request reads `decision.completed` back. A request that asks for
its own structured output fails: a decision agent's structured output is
always its decision. `HostBuilder.agent()` refuses a spec that implements
`build_decider()` and has tools, runtime tools, a sandbox or MCP servers.

The decider is built once with the runtime (`AgentRuntime.decider`) and closed
with it.

## Error Classification and Resumability

The runtime classifies errors as **retryable** (transient) or **terminal** (permanent) and retries transient failures automatically at the step level before emitting `REQUEST_FAILED`.

### Error Classification

[`errors.py`](./errors.py) provides `classify_error(error)` which pattern-matches error messages:

| Error pattern | `error_code` | `retryable` |
|---|---|---|
| Rate limits, 429 | `rate_limit_exceeded` | `True` |
| Timeouts | `timeout` | `True` |
| Connection/network errors | `network_error` | `True` |
| 502/503/504 server errors | `server_error` | `True` |
| Overloaded/capacity | `overloaded` | `True` |
| Malformed model response (Gemini, sent with 400) | `malformed_response` | `True` |
| Context length exceeded | `context_length_exceeded` | `False` |
| Auth errors, 401 | `auth_error` | `False` |
| Permission denied, 403 | `permission_denied` | `False` |
| Invalid request, 400 | `invalid_request` | `False` |
| Unknown errors | `None` | `None` (defaults to retryable) |

### Step-Level Retry

Transient errors are retried automatically at the step level using `retry_transient()` from [`errors.py`](./errors.py). The two hot paths — LLM planning (`step.plan`) and tool execution (`tool.call`) — are wrapped in retry logic with exponential backoff and jitter.

- **Max retries**: configurable via `DEFAULT_MAX_STEP_RETRIES` (default: 3)
- **Backoff**: exponential with jitter, capped at `DEFAULT_RETRY_MAX_DELAY` (default: 30s)
- **Non-retryable errors**: not retried, propagate immediately
- **Exhausted retries**: the final exception propagates to the workflow error handler

### Failure Handling

There are three layers of failure handling, each covering a different scenario:

| Failure type | Handled by | Developer action |
|---|---|---|
| Transient error (rate limit, timeout, network) | `retry_transient()` — in-process, immediate, with backoff | None — automatic |
| Retries exhausted or terminal error | `REQUEST_FAILED` emitted; the event closes `failed`. The companion's request, or the one it routed, saves its message as a failed board entry, which the next request reads with the error | Post the message again as a new event |
| Cancelled | `REQUEST_CANCELLED` emitted, after a board entry marks the message cancelled; the event closes `cancelled` | Post the message again as a new event |
| Final step with no answer (no text and no tool call, at any stop reason) | Retried once from the step's context; a second empty reply raises `EmptyResponseError`, `REQUEST_FAILED` with `error_code=empty_response` and the stop reason and provider `finish_status` in the message | Read `finish_status` on the step's `chat.end` or in the error; raise `max_tokens` if it was the token limit |
| Step budget exhausted (`max_steps`) | `REQUEST_FAILED` with `error_code=max_steps_exhausted`, `stop_reason=max_steps` | Raise `max_steps` or narrow the task |
| Process crash (OOM, kill, hardware) | The restarted process continues it from its events | None; after 10 recoveries it fails with `error_type=recovery_limit` |

**Step-level retry** covers transient errors during normal operation. If retries exhaust or the error is non-retryable, the workflow emits `REQUEST_FAILED` with `error_code` and `retryable` fields from `classify_error()` so the developer knows what happened.

**An empty final reply fails the request.** A model step with no tool call and no text, whether it ended normally or at the token limit, would otherwise complete the request with no answer. `plan_request_step` asks the model again once, from the context in the loop state, and records only the attempt that answered. A partial answer cut off at the token limit still completes, marked `truncated`.

**Budget exhaustion is a failure, not a completion.** An agent that spends its whole `max_steps` budget without finishing raises `MaxStepsExhaustedError`, so the request fails before turn persistence, structured-output finalization, or `REQUEST_COMPLETED`. This keeps an unfinished turn from being finalized into a schema-valid but empty business result that a workflow would thread into its next step.

**Process crash recovery** covers the case where an agent process dies mid-step (killed, OOM, hardware failure). No exception handler runs, so no `REQUEST_FAILED` is emitted, and the request stays `running` in `runtime_request`. The host restarts the process, and on startup its engine reads the agent's `running` requests and continues each from its events; work with no end event runs again. Only the agent's own process continues its requests, since recovery selects by `agent_id`. A host restart restarts every agent the same way. This is one query at startup; an idle process makes no others. Recovered requests take running slots like new ones, so at most `MASH_AGENT_MAX_RUNNING` continue at once.

### Request Status and Cancel

`AgentRuntime` exposes these for inspecting and controlling a request:

- `get_request_status(request_id)` reads the request's status from `runtime_request`: `running`, `completed`, `failed` or `cancelled`. A `running` request whose stream has gone quiet after a crash continues when its agent's process restarts.

- `cancel_request(request_id)` acks a pending interaction as cancelled, stops the loop at the next step boundary, saves a conversation request's message as a cancelled board entry and emits `REQUEST_CANCELLED`; the step in flight finishes and appends its events. A new request on the same session starts only once that step is done, so the two never run in one session at once. Idempotent on a request that is already terminal.

On the host, `GET /api/v1/agent/{agent_id}/request/{request_id}/status` and `GET /api/v1/agent/{agent_id}/trace/{trace_id}/status` read a request's status. Cancelling goes through the event (`POST /api/v1/sessions/{session_id}/events/{event_id}/cancel`): `Host.cancel_with_children` cancels the companion's request and its running children, the routed request among them, each through its own agent, skipping a child that fails to cancel. `GET /api/v1/agent/{agent_id}/sessions/{session_id}/requests` lists a session's requests newest first, filtered by `status` and `started_by`.

## Important Interfaces

### Runtime event interface

Use this when you need to change request replay/streaming behavior:

- `RuntimeEventType`
- `RuntimeEvent`
- `RuntimeStore`
- `PostgresRuntimeStore`

Questions that belong here:

- Do we need a new request lifecycle event?
- How should replay ordering or dedupe work?
- What should SSE clients be able to reconstruct from stored events?

### Request engine interface

Use this when you need to change how durable work is started or recovered:

- `RequestEngine`
- `RequestRun`

Questions that belong here:

- How is a request started durably?
- What do the events record, and how is a request rebuilt from them?
- How are recovery and cancel handled?

## Design Rules

These rules should keep the package understandable over time.

- `AgentRuntime` is the per-agent execution core.
- `AgentServer` is the per-agent transport wrapper.
- `Host` is agent lifecycle and the member list. Each process builds the
  same host from code, so the companion's process and the host agree on the
  members without passing them on the request.
- `RuntimeStore` is the append-only runtime event log boundary.
- `RequestEngine` is the workflow durability boundary.
- `memory_store` and `runtime_store` stay separate.
- Helper modules stay focused; they should not become a second public API.
- Event sourcing changes should usually land under `events/` or `requests.py`.
- Workflow durability changes should usually land under `engine/`.

## When Editing This Package

If you are making a change, ask first which boundary you are changing:

- **Agent behavior/configuration?**
  - start with `spec.py`, `factory.py`, or `context.py`

- **Request replay or streaming semantics?**
  - start with `events/` and `requests.py`

- **Durable execution semantics?**
  - start with `engine/`

- **HTTP/SSE contract?**
  - start with `server.py` or `client.py`

- **Hosts and routing members?**
  - start with `host/`

That separation is the point of this package layout.

## Mushy / Admin Thoughts

The runtime always enables textual thought summaries on its planning providers,
including request-scoped ones. Only Gemini currently implements enablement;
unsupported providers use a no-op default. No agent configuration is required.
The summaries remain in `chat.end`; answers and tool behavior
are unchanged. No interpreter lifecycle is involved.

`RuntimeStore.list_thought_traces(agent_id=None, limit=50, trace_id=None)` reads the latest
thought-bearing traces and all their nonempty summaries from one SQL snapshot.
Agent/trace filtering and nonempty-string qualification precede the trace limit.
Admin displays these words in full. The host uses its existing shared event
store; there is no separate Mushy service/store. The schema baseline has only its query index;
Thoughts needs no new tables. See [Mushy](../mushy/README.md).
