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
the host's members: the built-in workflow manager runs and schedules it for a
conversation, and the companion lists it under the manager. Agent-step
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
`workflow_input`, `attempt`, `app_id`, `policy_id`, `policy` (the run's
policy snapshot) and `origin_session_id` (the session that started the run or
its schedule, or None). `attempt` is 1 on the first run of a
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

`start_run` and `create_schedule` also take a `WorkflowDefinition` instead
of a workflow id: a workflow the workflow manager composed from the host's
agents (agent steps), its registered code steps (code references) and sandbox
code. It runs without being registered. Its `workflow_id` is a lowercase slug
(the manager's start with `composed-`) that no registered workflow uses; its
input is checked against the definition's `input_schema`. Only the workflow
manager starts or schedules one, through `POST /h2a/workflow-runs` and
`POST /h2a/workflow-schedules`, which copy the parent request's app, policy
and session. Run reads (`get_run`, `list_runs`, `cancel_run`,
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
known), and, for a scheduled workflow, a `done` or `notify` field on the last
step's output. A failure is `WorkflowDefinitionError`
(`400 WORKFLOW_DEFINITION_INVALID`).

The engine runs every step from this definition, never from the registry, so
a resume or a recovery after a redeploy runs the steps the run started with.
The registry is read only to look up the Python code steps the definition
references. A run whose referenced code step is no longer registered, or that
has no stored definition, fails when the host starts it.

## Runs

A run is one pass through the steps. `start_run` writes a `queued` row,
starts the run and returns. Run statuses are `queued`, `running`, and the
terminal `completed`, `failed` and `cancelled`; `result` holds the last
step's output.

- `max_attempts` (1 to 5, default 1) is how many attempts each step gets.
  When a step runs out, the run fails.
- `cancel_run(workflow_id, run_id)` ends a queued run at once and stops a
  running one at its next step boundary.

The runner runs each run as a task, at most 8 at a time per host.

## Schedules

A schedule repeats a workflow: it starts a new run at the times of a cron
expression. `create_schedule(workflow, cron=..., until=None, run_now=False,
...)` takes the same workflow, input, attempts, app, policy and origin
session as `start_run` ([`schedule.py`](./schedule.py)).

- `cron` has 5 fields (minute, hour, day of month, month, day of week) and is
  read in UTC. Mash does no time zone conversion: an application that wants
  7am Pacific sends `0 15 * * *`. Parsing uses `croniter`.
- The first run is due at the first cron time after the schedule is created,
  or at once with `run_now`. Each next run is due at the first cron time
  after the previous run ended, so runs never overlap: a cron time that
  passes while a run goes on is skipped, and a host that was down at a cron
  time runs once when it is back.
- Bounds: cron times at least 5 minutes apart. Cron times less than an hour
  apart need an `until` at most 24 hours away; hourly or rarer ones may run
  until cancelled (`WorkflowScheduleError`, `400 WORKFLOW_SCHEDULE_INVALID`).
- The last step outputs `done`, `notify` or both. `done: true` ends the
  schedule. `notify: true` reports the run to the schedule's session.
- A run starts from the previous completed run's last output, merged over the
  schedule's input.
- Each run copies the schedule's definition and reads its policy when it
  starts, so policy changes apply to the next run. A schedule whose policy no
  longer exists ends `failed`.
- Three failed runs in a row pause the schedule.
- A run's id is the schedule's token and a run number
  (`mw:<runner>:<workflow>:<token>-<n>`), so firing twice writes one run.

A schedule is `active`, `paused` or `ended`, with an `end_reason` of `done`,
`until`, `cancelled` or `failed`.

- `pause_schedule(id)` stops it firing. A run in flight finishes and books
  nothing.
- `resume_schedule(id)` sets the next run to the first cron time after now;
  cron times missed while paused are skipped. A schedule resumed after its
  `until` ends.
- `cancel_schedule(id)` ends it and stops its run in flight at the next step
  boundary.
- `edit_schedule(id, cron=..., until=..., workflow_input=..., max_attempts=...)`
  changes only the fields it names; `until=None` removes the end. The result
  must stay within the cron bounds and the input must pass the workflow's
  input contract. A new input replaces the old one whole and drops the saved
  output, so the next run starts from the new input. An active schedule
  waiting for its next run is due at the new cron's next time; a paused one
  stays paused, and a run in flight keeps what it started with.
- Pausing, resuming or editing an ended schedule raises
  `WorkflowScheduleEndedError` (`409`). A `dedup_key` admits one open (active or paused) schedule per
  workflow and key (`DuplicateWorkflowScheduleError`, `409`).

A scheduler loop on the host fires each active schedule whose next run is
due: in one transaction it writes the run and clears the due time. When the
run ends, the runner settles the schedule once (`settled_run_id`): it saves
the output, counts failures, decides whether the schedule ends, pauses or
runs next, and posts the report. On start the host settles any schedule
whose last run ended unsettled.

## Reports

A one-off run started with an `origin_session_id` reports back to that
session when it ends. A schedule's run reports there when its last step says
`notify: true` or it fails, and the schedule reports once when it ends. The
runner posts each through `EventService.post_event`:

- `event_id` `run:<run_id>:exit` for a run, `schedule:<schedule_id>:end` for
  a schedule's end, so posting it again is a no-op. When a run's `done` ends
  its schedule, the end event is the only report;
- `source` `workflow` (clients can post only `user`);
- `message`: one line with the workflow, how it ended, the next run for a
  schedule that goes on, and the output;
- `metadata`: the run as it ended: `run_id`, `workflow_id`, `status`,
  `error`, `input`, `output` (in full), and for a schedule's run or end,
  `schedule` (`schedule_id`, `cron`, `until`, `status`, `end_reason`,
  `next_fire_at`, `fires`, `failures`);
- the app and policy.

The event queues behind whatever runs in the session. The companion routes it
to the workflow manager with no model call. The manager writes the user a
report from the board and the event line, reading the full output with
`manage_workflow` when it needs it, and its turn goes on the board as one
entry, labelled `workflow exit`. Agent steps never run in the origin session: they
share `run_session_id(run_id)`, so runs never write to the conversation's
board. Their tools still read which session the run is for with
`mash.logging.get_event_session_id()`, and code steps with
`ctx.origin_session_id`. Both are None for a run started outside a session.

## Durability and resume

A run's durable state is its rows in the workflow store. Each step records its
input and output in `workflow_steps`, so a run continues from them: a
`completed` step is skipped and its stored output feeds the next step.

- On start, after the API server has bound what code steps use, the host
  continues the runs under its runner id that are `queued` or `running`
  (`Host.recover_workflow_runs()`) and fires the schedules under it. A run
  continued 10 times without finishing fails. The runner id
  (`MASH_RUNNER_ID`, default `default`) must stay the same across restarts.
- `resume_run(run_id)` puts a failed or cancelled one-off run back in the
  queue under the same `run_id`; it reruns from the first step that did not
  complete. An agent step submits under a request id fixed by run, step and
  attempt, so after a crash it reattaches to the request it started, and
  after a resume it starts a new one. A completed run, and any run a schedule
  fired, is rejected with `WorkflowResumeNotSupportedError` (HTTP 409): a
  schedule's next run is its retry.
- A `dedup_key` admits one queued or running run per workflow and key; a
  second gets `DuplicateWorkflowRunError` (HTTP 409).

A step may declare `timeout_s`; exceeding it fails the step, not a retry.
A sync `CodeStep` body runs in a thread of its own, off the host's event
loop. A thread can't be stopped, so at the deadline the step fails and the
body keeps running in the background until it returns. A resume can start the
step again while the old body still runs, so a body with external effects
keys them on `ctx.run_id`, `ctx.step_id` and `ctx.attempt`. An async body is
cancelled at the deadline.

## Storage

Four tables, owned by the workflow layer (the shared schema baseline
`001_baseline.sql` and `002_workflow_schedules.sql`):

- `workflow_runs`: one row per run (status, `workflow_input`, `definition`,
  `schedule_id`, `carry` (the previous run's output it started from),
  `max_attempts`, `origin_session_id`, `dedup_key`, `app_id`, `policy_id`,
  `policy`, `result`, timing, and `recoveries`).
- `workflow_steps`: one row per step, keyed by `(run_id, step_id)` (status,
  input/output snapshots, attempt, `agent_request_id`).
- `workflow_step_events`: append-only lifecycle audit keyed by
  `(run_id, step_id, attempt, event_type)`. This is what makes **code** steps
  observable, since they emit no agent runtime events.
- `workflow_schedules`: one row per schedule (`definition`, `workflow_input`,
  `max_attempts`, `cron`, `until`, `status`, `end_reason`, `next_fire_at`,
  `fires`, `failures`, `last_run_id`, `settled_run_id`, `last_output`,
  `origin_session_id`, `app_id`, `policy_id`, `dedup_key`, timing).

`WorkflowStore` ([`store.py`](./store.py)) is opened and shared by `Host`.

A run that finishes takes a `finished_seq`, and the
host's OTLP exporter, when one is configured, exports runs in that order: a
`mash.workflow <workflow_id>` root span (with `mash.workflow_schedule_id` for
a schedule's run) and one `mash.workflow.step <step_id>` span per step, and
each agent step's request nested under its step. See
[`../otel/workflows.py`](../otel/workflows.py).

## Service and API

`WorkflowService`:

- `list_workflows()` / `list_runs(workflow_id, ...)` / `get_run(workflow_id, run_id)`:
  runs read from the store, queued ones included; `list_runs` filters by
  `origin_session_id` or `schedule_id`.
- `start_run(workflow_id, ...)`: start one run.
- `cancel_run(workflow_id, run_id)`: cancel a run that hasn't ended.
- `resume_run(workflow_id, run_id)`: continue a failed or cancelled one-off
  run from its completed steps.
- `create_schedule(workflow, cron=..., ...)`, `list_schedules(...)`,
  `get_schedule(id)` (with its newest runs), `edit_schedule(id, ...)`,
  `pause_schedule(id)`, `resume_schedule(id)`, `cancel_schedule(id)`.
- `list_run_step_events(...)`: the step audit trail.
- `stream_run_events(...)`: SSE from the store, so code steps are visible. The store wakes a run's streams when it records a step event or finishes the run; a quiet stream sends a keep-alive every 15 s.

HTTP (via `mash.api`):

- `GET  /api/v1/workflow`
- `GET  /api/v1/workflow/{workflow_id}`
- `POST /api/v1/workflow/{workflow_id}/run` (`input`, `max_attempts`, `app_id`, `policy_id`, `dedup_key`, `origin_session_id`)
- `POST /api/v1/workflow/{workflow_id}/schedules` (`cron`, `until`, `run_now`, `input`, `max_attempts`, `app_id`, `policy_id`, `dedup_key`, `origin_session_id`)
- `GET  /api/v1/workflow-schedules`, `GET /api/v1/workflow-schedules/{schedule_id}`
- `PATCH /api/v1/workflow-schedules/{schedule_id}` (`cron`, `until`, `input`, `max_attempts`)
- `POST /api/v1/workflow-schedules/{schedule_id}/pause`, `.../resume`, `.../cancel`
- `GET  /api/v1/workflow/{workflow_id}/runs`, `GET /api/v1/workflow-runs`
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
  "step_id": "summarize",
  "instruction": "...the step's instruction, when it has one...",
  "workflow_input": { ... },
  "input": { ...coerced step input == workflow_input merged with prior output... }
}
```

A schedule's run's first step also sees the previous run's last output in
`input`; one-off runs share nothing. The agent must return structured output
matching the step's stored output schema; that becomes the next step's
threaded input.

## CLI

- `/workflow list`
- `/workflow run <workflow_id> [dedup_key] [--attempts N] [--no-follow] [--input JSON_OBJECT]`
- `/workflow schedule <workflow_id> --cron MIN HOUR DAY MONTH WEEKDAY [--for 2h] [--now] [--key KEY] [--attempts N] [--input JSON_OBJECT]`
- `/workflow schedules`: every schedule on the host
- `/workflow runs`: this conversation's schedules and runs, and their reports
- `/workflow status <schedule_id>` or `/workflow status <workflow_id> <run_id>`
- `/workflow edit <schedule_id> [--cron MIN HOUR DAY MONTH WEEKDAY] [--for 2h | --no-end] [--attempts N] [--input JSON_OBJECT]`
- `/workflow pause <schedule_id>`
- `/workflow resume <schedule_id>` or `/workflow resume <workflow_id> <run_id>`
- `/workflow cancel <schedule_id>` or `/workflow cancel <workflow_id> <run_id>`
