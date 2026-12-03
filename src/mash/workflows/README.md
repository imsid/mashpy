# Workflows

`src/mash/workflows` is the workflow layer on top of the Mash agent runtime. A workflow is an ordered pipeline of typed steps with deterministic,
code-owned control flow; nondeterminism (an agent run, an external call) is
contained inside steps with schema-checked boundaries. Runs are durable (an
interrupted run continues from its completed steps) and observable (a per-step
audit trail in a dedicated store).

Every workflow is a **step pipeline**: an ordered `steps` list run by the
forward-pipeline engine ([`engine.py`](./engine.py)). There is no alternative
execution shape. Dynamic control flow (fan-out over rows, conditional work)
lives inside a `CodeStep` body, keyed on the step's stable identities.

## Steps

Each step is one of:

- **`CodeStep`** — deterministic Python: `run(inp, ctx) -> output`, sync or async.
  Pydantic-typed on both edges. Authored in Python only. A body may submit and
  await many agent requests itself. Declare any statically known agent
  dependencies with `agent_ids=[...]`; registration validates them and tooling
  can discover them.
- **`AgentStep`** — one run of a registered agent's loop. `output` may be a
  pydantic model or a JSON-schema dict; either becomes the request's
  structured-output schema. `input` may be a pydantic model or `None`
  (passthrough). An optional `instruction` tells the agent what the step is
  for, and an optional `skill_name` tells it to load a skill first.
- **`SandboxCodeStep`** — Python `code` with JSON-schema `input` (or `None`)
  and `output`, run in the run's own folder of the policy's sandbox
  ([`sandbox_steps.py`](./sandbox_steps.py)). The code reads its input as JSON
  on stdin and prints one JSON object on stdout, which is checked against
  `output`. The folder is `wfrun-<hash of run id>`, with a uid of its own, so
  runs don't see each other's files. A sandbox has no secrets and no host
  access: work that needs the app's database, APIs or secrets is a `CodeStep`.

Agent and sandbox steps are data, so a model can write them; `CodeStep`s are
what the app owns.

Step *n*'s `output` threads into step *n+1*'s `input`, merged over the immutable
`workflow_input`. The final step's output is the run result. `WorkflowSpec`
validates the pipeline at build time (unique ids, typed I/O, and — when
`input_model` is set — field-level adjacency between steps).

```python
from pydantic import BaseModel
from mash.workflows import AgentStep, CodeStep, StepContext, WorkflowSpec


class ScanIn(BaseModel):
    repo_url: str

class ScanOut(BaseModel):
    files_changed: list[str]
    head_sha: str

class SummaryOut(BaseModel):
    summary: str
    head_sha: str


def scan(inp: ScanIn, ctx: StepContext) -> ScanOut:
    ...


CHANGELOG = WorkflowSpec(
    workflow_id="changelog",
    input_model=ScanIn,
    steps=[
        CodeStep(step_id="scan", run=scan, input=ScanIn, output=ScanOut),
        AgentStep(step_id="summarize", agent_id="writer", input=ScanOut, output=SummaryOut),
    ],
)
```

Register with `HostBuilder().workflow(CHANGELOG)`. The workflow becomes one of
the host's members, so the companion can route a message to it. Agent-step
agents are auto-registered from their `agent_spec`.

A host built from workflows alone is a supported deploy shape:
`HostBuilder().workflow(spec).build()` with zero `.agent()` calls serves only
workflow runs. A `WorkflowSpec` of pure `CodeStep`s references no agents;
`AgentStep`s still require their `agent_id` to resolve on the host. The run
endpoints take any registered workflow, member or not.

## Idempotency

Step execution is at-least-once: a step the host died in runs again when the
run continues. Pure transforms rerun safely. A step with external effects must
dedupe on a stable key. `StepContext` carries `run_id`, `step_id`,
`workflow_input`, `attempt`, `app_id`, `policy_id` and `policy` (the run's
policy snapshot). `attempt` is 1 on the first run of a
step, stays the same when the host died in the step, and goes up by one when a
failed step is resumed, so a key that includes it retries the effect on resume
and reattaches after a crash. The framework never invents a key or classifies
steps.

## The run's app and policy

A run acts for one app under one policy:
`start_run(workflow_id, app_id=..., policy_id=...)`, or `app_id` and
`policy_id` next to `input` on `POST /workflow/{id}/run`. Both are required
when the workflow submits agent requests, that is when it has an `AgentStep`
or a `CodeStep` that declares `agent_ids` (`WorkflowSpec.uses_agents`)
(`WorkflowIdentityRequiredError`, `400 APP_AND_POLICY_REQUIRED` over the API);
otherwise they are optional. The policy must exist. The run stores both in
`workflow_runs` with a snapshot of the policy taken at start, every agent step
submits under them, and a code step that submits its own agent requests passes
`ctx.app_id`, `ctx.policy_id` and `ctx.policy` to `post_inline_agent_request`.
Those requests' code runs in that policy's sandbox. A resumed run keeps its
app and its policy snapshot. A run has no session and does not wait in any
session's queue.

On a host with browsers, a code step drives the run policy's browser with
`ctx.browser()`, an async context manager that yields a Playwright
`BrowserContext` over CDP (`pip install 'mashpy[browser]'`). It is the
policy's profile, signed in wherever someone signed in under the policy, with
no site list: workflow code is the app's own. A policy whose `browser_sites`
is `[]` refuses it. Pages the block opens close when it ends. A known flow can run
here and fall back to an `AgentStep` with browser tools when the page has
changed. An agent step that needs a sign-in fails at once, since nobody is
watching the run; an interactive request does the sign-in, and the next run
uses the session.

```python
async def fetch_bill(inp: BillIn, ctx: StepContext) -> BillOut:
    async with ctx.browser() as browser:
        page = await browser.new_page()
        await page.goto("https://www.pge.com/myaccount/billing")
        ...
```

A code step that fans out over many agent requests submits each under a
request id built from the run, the step and the item, and records per-item
progress in a durable ledger, so a rerun of the step reattaches to the requests
already started and skips the items already done. Masher's `run-experiment`
steps work this way.

## Composed workflows

`start_run` also takes a `WorkflowDefinition` instead of a workflow id: a
workflow the companion composed from the host's agents (agent steps), its
registered code steps (code references) and sandbox code. It runs without
being registered. Its `workflow_id` is a lowercase slug (the companion's start
with `composed-`) that no registered workflow uses; its input is checked
against the definition's `input_schema`. Only the companion starts one,
through `POST /h2a/workflow-runs`, which copies the parent request's app,
policy and session. Run reads (`get_run`, `list_runs`, `cancel_run`,
`resume_run`, the step events and the stream) work for composed runs as for
registered ones, and `list_session_runs(origin_session_id)` lists the runs a
conversation started.

## The definition on the run

A run stores the definition it executes in `workflow_runs.definition`
([`definition.py`](./definition.py)). `start_run` serializes the registered
spec onto the run when it starts it:

- an `AgentStep` is stored whole, as data: agent id, skill, input and output
  JSON schemas, timeout. Its input is coerced against the stored input schema
  (defaults filled, undeclared fields dropped, then validated) and its output
  validated against the stored output schema.
- a `CodeStep` is stored as a reference, `{"kind": "code", "step_id": ...,
  "workflow_id": ...}`, naming the registered workflow that defines it.

Sandbox code steps are stored whole too: code, schemas, timeout.

Before a run starts, `validate_definition` checks the definition: unique step
ids, every agent id on the host, every code reference resolving, valid JSON
schemas, adjacent steps fitting (each required input field comes from the
workflow input or the previous step's output, when the input schema is
known), and, for a scheduled run, a `done` field on the last step's output. A
failure is `WorkflowDefinitionError` (`400 WORKFLOW_DEFINITION_INVALID`).

The engine runs every step from this definition, never from the registry, so
a resume or a recovery after a redeploy runs the steps the run started with.
The registry is read only to look up the Python code steps the definition
references. A run whose referenced code step is no longer registered, or that
has no stored definition, fails when the host starts it.

## Ticks, schedules and exits

A run repeats its steps once per **tick** until it exits. `start_run` takes an
optional `schedule`, `{"every": seconds, "expires_at": epoch seconds}`
([`schedule.py`](./schedule.py)):

- Without a schedule the run ticks once and completes.
- With one, the first tick runs at once. After each tick the last step's
  output decides: `done: true` completes the run; otherwise the run goes
  `waiting` with `next_tick_at = now + every`, or `expired` when that would
  fall past `expires_at`. A scheduled run's last step must declare a `done`
  output field (`WorkflowScheduleError`, `400 WORKFLOW_SCHEDULE_INVALID`).
- Bounds: `every` at least 5 minutes, `expires_at` at most 24 hours after the
  run starts.
- A tick's first step sees the previous tick's last output merged over
  `workflow_input`. `ctx.tick` and the agent-step envelope's `tick` say which
  tick it is.
- `max_attempts` (1 to 5, default 1) is how many attempts each step gets.
  When a step runs out, the tick fails and the run exits `failed`.
- `cancel_run(workflow_id, run_id)` ends a waiting or queued run at once and
  stops a tick in flight at its next step boundary.

## Exit events

A run started with an `origin_session_id` reports back to that session. When
the run ends, for any reason, the runner posts an event there through
`EventService.post_event`:

- `event_id` `run:<run_id>:exit`, so posting it again is a no-op;
- `source` `workflow` (clients can post only `user`);
- `message`: one line with the workflow, the exit reason and the last output;
- `metadata`: the run as it ended: `run_id`, `workflow_id`, `status`,
  `exit_reason`, `error`, `input`, `schedule`, `tick`, `output` (in full);
- the run's `app_id` and `policy_id`.

The event queues behind whatever runs in the session. The companion doesn't
classify it: it writes the user a report on the run from the board and the
event's metadata, and puts the exit line and the report on the board as one
entry, labelled `workflow exit`. Agent steps
never run in the origin session: they share `run_session_id(run_id)`, so ticks
never write to the conversation's board.

Run statuses are `queued`, `running`, `waiting` (between ticks), and the
terminal `completed`, `failed`, `cancelled`, `expired`. A run that ended has
an `exit_reason`: `done`, `failed`, `cancelled` or `expired`. `result` holds
the last finished tick's last output.

The runner runs each tick as a task, at most 8 at a time per host; a waiting
run holds no slot. A scheduler loop on the host starts each waiting run's tick
when it is due.

## Durability and resume

A run's durable state is its rows in the workflow store. Each step records its
input and output in `workflow_steps`, per tick, so a tick continues from them:
a `completed` step is skipped and its stored output feeds the next step.

- On start, after the API server has bound what code steps use, the host
  continues the runs under its runner id that are `queued` or `running`
  (`Host.recover_workflow_runs()`). A run continued 10 times without finishing
  fails. The runner id (`MASH_RUNNER_ID`, default `default`) must stay the
  same across restarts.
- `resume_run(run_id)` puts a failed or cancelled run back in the queue under
  the same `run_id`; it reruns its tick from the first step that did not
  complete. An agent step submits under a request id fixed by run, tick, step
  and attempt, so after a crash it reattaches to the request it started, and
  after a resume it starts a new one. A completed or expired run is rejected
  with `WorkflowResumeNotSupportedError` (HTTP 409).
- `start_run(workflow_id, ...)` writes a `queued` row with a fresh `run_id`,
  starts its first tick and returns. A `dedup_key` admits one queued, running
  or waiting run per workflow and key; a second gets
  `DuplicateWorkflowRunError` (HTTP 409).

A step may declare `timeout_s`; exceeding it fails the step, not a retry.
A sync `CodeStep` body runs in a thread of its own, off the host's event
loop. A thread can't be stopped, so at the deadline the step fails and the
body keeps running in the background until it returns. A resume can start the
step again while the old body still runs, so a body with external effects
keys them on `ctx.run_id`, `ctx.step_id` and `ctx.attempt`. An async body is
cancelled at the deadline.

## Storage

Three tables (in the shared schema baseline `001_baseline.sql`, with
`workflow_runs.app_id`, `policy_id` and `policy` from
`022_app_and_policy.sql`, `definition` from
`029_workflow_run_definition.sql`, and the tick columns from
`030_workflow_ticks.sql`, and `origin_session_id` from
`031_workflow_origin_session.sql`), owned by the workflow layer:

- `workflow_runs` — one row per run (status, `workflow_input`, `definition`,
  `schedule`, `tick`, `next_tick_at`, `exit_reason`, `max_attempts`,
  `origin_session_id`, `dedup_key`,
  `app_id`, `policy_id`, `policy`, `result`, timing, and `recoveries` from
  `011_durable_state.sql`).
- `workflow_steps` — one row per tick and step, keyed by
  `(run_id, tick, step_id)` (status, input/output snapshots, attempt,
  `agent_request_id`).
- `workflow_step_events` — append-only lifecycle audit keyed by
  `(run_id, tick, step_id, attempt, event_type)`. This is what makes **code** steps
  observable, since they emit no agent runtime events.

`WorkflowStore` ([`store.py`](./store.py)) is opened and shared by `Host`.

A run that finishes takes a `finished_seq` (`010_otel_export.sql`), and the
host's OTLP exporter, when one is configured, exports runs in that order: a
`mash.workflow <workflow_id>` root span with one `mash.workflow.step <step_id>`
span per step, and each agent step's request nested under its step. See
[`../otel/workflows.py`](../otel/workflows.py).

## Service and API

`WorkflowService`:

- `list_workflows()` / `list_runs(workflow_id, ...)` / `get_run(workflow_id, run_id)`
  — runs read from the store, queued ones included.
- `start_run(workflow_id, ...)` — start a run, optionally on a schedule.
- `cancel_run(workflow_id, run_id)` — cancel a run that hasn't ended.
- `resume_run(workflow_id, run_id)` — continue a failed or cancelled run from
  its completed steps; rejects a completed or expired one.
- `list_run_step_events(...)` — the step audit trail.
- `stream_run_events(...)` — SSE from the store, so code steps are visible. The store wakes a run's streams when it records a step event or finishes the run; a quiet stream sends a keep-alive every 15 s.

HTTP (via `mash.api`):

- `GET  /api/v1/workflow`
- `GET  /api/v1/workflow/{workflow_id}`
- `POST /api/v1/workflow/{workflow_id}/run` (`input`, `schedule`, `max_attempts`, `app_id`, `policy_id`, `dedup_key`)
- `GET  /api/v1/workflow/{workflow_id}/runs`
- `GET  /api/v1/workflow/{workflow_id}/runs/{run_id}`
- `POST /api/v1/workflow/{workflow_id}/runs/{run_id}/resume`
- `POST /api/v1/workflow/{workflow_id}/runs/{run_id}/cancel`
- `GET  /api/v1/workflow/{workflow_id}/runs/{run_id}/step-events`
- `GET  /api/v1/workflow/{workflow_id}/runs/{run_id}/events` (SSE)

## Agent-step envelope

An agent step receives a JSON message:

```json
{
  "workflow_id": "changelog",
  "workflow_run_id": "mw:...:changelog:abc",
  "tick": 0,
  "step_id": "summarize",
  "instruction": "...the step's instruction, when it has one...",
  "workflow_input": { ... },
  "input": { ...coerced step input == workflow_input merged with prior output... }
}
```

A tick's first step also sees the previous tick's last output in `input`;
runs share nothing. The agent must return
structured output matching the step's stored output schema; that becomes the next
step's threaded input.

## CLI

- `/workflow list`
- `/workflow run <workflow_id> [dedup_key] [--every 10m --for 2h] [--attempts N] [--no-follow] [--input JSON_OBJECT]`
- `/workflow runs`: this conversation's runs, and the reports of runs that ended
- `/workflow status <workflow_id> <run_id>`
- `/workflow resume <workflow_id> <run_id>`
- `/workflow cancel <workflow_id> <run_id>`
