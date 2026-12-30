---
title: Workflows
description: A Mash workflow is an ordered pipeline of typed steps. A run stores the steps it executes and reports back to the conversation that started it; a schedule starts a new run at the times of a cron expression.
date: 2026-12-03
author: imsid
tags:
  - architecture
  - workflows
---

# Workflows

A workflow is an ordered pipeline of typed steps. A step is a Python function,
a run of an agent, or a short program in the sandbox, and each step's output
goes to the next one. Workflows are for work that should run the same steps
every time, such as a weekly report.

A workflow runs once or on a cron schedule. The app registers workflows in
code, and the built-in workflow manager can also write one when a user asks for
something no registered workflow does. Mash stores the result of each step, so
a run that is interrupted continues with the steps it has left.

## Steps

This workflow writes a weekly digest of a product's metrics. The first step
gets the numbers with a fixed query, in Python. The second has an agent called
`analyst` write the summary:

```python
from pydantic import BaseModel, Field

from mash import AgentStep, CodeStep, StepContext, WorkflowSpec

class WeeklyMetricsRequest(BaseModel):
    week_start: str = Field(description="The Monday the week starts on, as YYYY-MM-DD")

class MetricsSnapshot(BaseModel):
    week_start: str
    signups: int
    churn_rate: float
    churn_by_plan: dict[str, float]

class MetricsDigest(BaseModel):
    summary: str
    highlights: list[str]

def pull_metrics(request: WeeklyMetricsRequest, _context: StepContext) -> MetricsSnapshot:
    row = weekly_metrics(request.week_start)
    return MetricsSnapshot(week_start=request.week_start, **row)

WEEKLY_METRICS = WorkflowSpec(
    workflow_id="weekly-metrics",
    input_model=WeeklyMetricsRequest,
    metadata={
        "display_name": "Weekly metrics digest",
        "description": "Pulls one week's signups and churn and writes a digest.",
    },
    steps=[
        CodeStep(step_id="pull", run=pull_metrics,
                 input=WeeklyMetricsRequest, output=MetricsSnapshot),
        AgentStep(step_id="digest", agent_id="analyst",
                  instruction="Write the week's digest for the channel.",
                  input=MetricsSnapshot, output=MetricsDigest),
    ],
)
```

A step is one of three kinds:

- `CodeStep`: a Python function, sync or async, typed with pydantic on both
  edges. It is the app's own code, so it can reach the app's database, APIs
  and secrets.
- `AgentStep`: one run of a registered agent's loop. `instruction` says what
  the step is for, an optional `skill_name` loads a
  [skill](skills-on-demand.md) first, and `output` (a pydantic model or a JSON
  schema) becomes the request's [structured output](one-llm-contract.md).
- `SandboxCodeStep`: a short Python program, with JSON schemas for its input
  and output, run in the policy's sandbox. It reads its input as JSON on stdin
  and prints one JSON object on stdout.

Before each step, the framework merges the previous step's output over
`workflow_input`, the payload the trigger supplied, and coerces the result
into the step's input. The last step's output is the run result. The `steps`
list is the control flow: a reviewer reads it in one place, a unit test calls
`pull_metrics` directly, and a change to the pipeline is a diff.

Workflows register on the host next to agents with
`.workflow(WEEKLY_METRICS)`, and the companion can route a message to one. A
host can be workflows alone: `HostBuilder().workflow(spec).build()` with no
`.agent()` calls serves only workflow runs. `WorkflowSpec` checks the pipeline
when the host is built: unique step ids, typed edges, and, with `input_model`
set, that every field a step requires comes from the input or the step
before it.

## The definition on the run

When a run starts, it stores the steps it will execute in
`workflow_runs.definition`. Agent and sandbox steps are stored whole, as
data. A code step is stored as a reference to the registered workflow and
step that define it:

```json
{
  "workflow_id": "weekly-metrics",
  "steps": [
    {"kind": "code", "step_id": "pull", "workflow_id": "weekly-metrics"},
    {"kind": "agent", "step_id": "digest", "agent_id": "analyst",
     "instruction": "Write the week's digest for the channel.",
     "input_schema": {...}, "output_schema": {...}}
  ]
}
```

The engine runs every run, resume and recovery from this definition, so a run
that spans a deploy keeps the steps it started with. The registry is read only
to find the Python behind a code reference; a run whose code step is gone
fails when the host starts it. `validate_definition` checks every definition
before its run starts, registered or composed: step ids, agent ids on the
host, code references, JSON schemas, adjacent steps fitting, and a `done` or
`notify` field on a scheduled workflow's last step.

## Agent steps

The agent gets each step as a JSON message. This is the one for the `digest`
step:

```json
{
  "workflow_id": "weekly-metrics",
  "workflow_run_id": "mw:…",
  "step_id": "digest",
  "instruction": "Write the week's digest for the channel.",
  "workflow_input": { "week_start": "2026-11-16" },
  "input": { "week_start": "2026-11-16", "signups": 412, "churn_rate": 0.021,
             "churn_by_plan": { "pro": 0.012, "team": 0.034 } }
}
```

The request runs on the agent directly, without the companion. Every agent
step of a run shares one session, `run_session_id(run_id)`, and never writes
to a conversation's board. It starts from the agent's system prompt and this
message, so each step is self-contained. Inside it the model reasons, calls
tools and may use the policy's sandbox.

Nobody watches a run, so its agent steps run in auto mode: the request gets
none of the tools that wait on a person. Approval-gated tools, `AskUser` and
the browser handoff are removed before the loop starts. If the analyst's own
query tool needs approval, for example, it isn't available in a step, and a
code step like `pull` runs the query instead. A site that needs a sign-in is
signed in to beforehand, in a conversation, and the run uses that browser
profile.

## Sandbox steps

A `SandboxCodeStep` is for deterministic checks a model would otherwise do in
its head, such as comparing a price with a threshold:

```python
import json, sys
data = json.load(sys.stdin)
print(json.dumps({"price": data["price"], "done": data["price"] < 20}))
```

The step writes its code to the run's own folder in the policy's sandbox,
`wfrun-<hash of the run id>`, with a uid of its own, runs it with the input on
stdin, and checks what it printed against the output schema. The sandbox has
no secrets and no host access, so work that needs the app's data is a
`CodeStep`. Agent and sandbox steps are data, which is what lets a model
write a workflow.

## Runs

A run is one pass through the steps. `start_run` writes a `queued` row and
starts it. `max_attempts`, 1 to 5, is how many tries each step gets; when a
step runs out, the run fails. The host runs at most 8 runs at a time.

```mermaid
stateDiagram-v2
    [*] --> queued: start_run, or a schedule fires
    queued --> running
    running --> completed: last step done
    running --> failed: a step runs out of attempts
    queued --> cancelled: cancel_run
    running --> cancelled: cancel_run, at the next step
    completed --> [*]
    failed --> [*]
    cancelled --> [*]
```

## Schedules

A schedule repeats a workflow. It holds the workflow's definition and input, an
app and policy, and a 5-field cron expression read in UTC. Each time it fires
it starts a new run. A schedule of `0 9 * * 1` runs the digest every Monday at
9:00 UTC. Mash converts no time zones: a team that wants 9am Pacific sends `0
17 * * 1` and moves it for daylight saving if it cares.

```bash
curl -X POST http://127.0.0.1:8000/api/v1/workflow/weekly-metrics/schedules \
  -H "Content-Type: application/json" \
  -d '{"cron": "0 9 * * 1", "app_id": "growth", "policy_id": "growth"}'
```

The first run is due at the first cron time after the schedule is created, or
at once with `run_now`. Each next run is due at the first cron time after the
previous run ended, so two runs of a schedule never overlap. A cron time that
passes while a run is going is skipped. A host that was down at 9:00 runs
once when it comes back, then follows the cron again.

Cron times must be at least 5 minutes apart. A cron that fires more than
once an hour is a watch, and needs an `until` at most 24 hours away. Hourly or
rarer crons can run until someone cancels them.

The last step's output decides what happens to the schedule. It must declare
`done`, `notify`, or both:

- `done: true` ends the schedule. A watch says it when it has found what it
  looked for.
- `notify: true` reports this run to the conversation that set up the
  schedule. A weekly digest says it every time; an hourly check says it only
  when something needs the user.

A run's first step sees the previous completed run's last output merged over
the schedule's input, so a watch can carry what it saw last time. Each run
reads the policy when it starts, so a policy change applies to the next run.
Three failed runs in a row pause the schedule. A paused schedule fires
nothing until it is resumed, from the first cron time after the resume.
Cancel ends it for good and stops its run in flight at the next step.

## Composed workflows

A user can ask for something no registered workflow does. The
[companion](companion.md) hands the message to the workflow manager, which
writes a workflow from the host's agents, its registered code steps and sandbox
code and starts it with `compose_workflow`. Suppose a user asks it to check a
competitor's team plan price every hour today and say if it drops below $20.
The manager writes two steps and a schedule:

- an agent step on `researcher`, an agent that can read websites, with the
  instruction to find the team plan's current price, and an output schema with
  `price`;
- a sandbox step that compares `price` with 20 and outputs `done`;
- cron `0 * * * *`, `run_now`, and `until_in_seconds` to the end of the day.

The companion checks the definition with `validate_definition`, retries once
with the error if it fails, asks the user for any input it could not fill, and
creates the schedule through the host relay under the event's app and policy.
The workflow id is a slug such as `composed-team-price-watch`. A composed
workflow runs without being registered, and the run and schedule reads, cancel
and resume work for it as for a registered one. It never contains host code
beyond references to code steps the app registered.

## Reports

A one-off run started with an `origin_session_id` reports back to that session
when it ends. A schedule reports to the session that set it up: a run when its
last step says `notify: true` or it fails, and the schedule once when it ends.
The companion sets the session to the conversation the message came from. If
the price check above finds $18 on its fourth run, its `done` ends the schedule
and the host posts:

```json
{
  "event_id": "schedule:ms:…:end",
  "source": "workflow",
  "message": "Workflow 'composed-team-price-watch' schedule ms:… ended: done. Last run mw:…-4: completed. Output: {\"done\": true, \"price\": 18}",
  "metadata": {"run_id": "mw:…-4", "status": "completed", "input": {...},
               "output": {"done": true, "price": 18},
               "schedule": {"schedule_id": "ms:…", "cron": "0 * * * *",
                            "status": "ended", "end_reason": "done", ...}}
}
```

A run's report is `run:<run_id>:exit`. The event id makes a second post a
no-op. The event queues behind whatever runs in the session, and the workflow
manager writes the user a report from it and the board. The report goes on the
board, so the user's next message can follow up on it. [Events and
sessions](events-and-sessions.md#events-the-host-posts) covers how an
application sees an event it didn't post.

## App and policy

A run acts for an app under a policy:

```bash
curl -X POST http://127.0.0.1:8000/api/v1/workflow/weekly-metrics/run \
  -H "Content-Type: application/json" \
  -d '{"app_id": "growth", "policy_id": "growth", "input": {"week_start": "2026-11-16"}}'
```

Both are required when the workflow submits agent requests or uses the sandbox.
The run stores them with a snapshot of the policy, and every step runs under
them. `StepContext.app_id`, `.policy_id` and `.policy` expose them to code
steps. A run takes no session queue, so a scheduled run never waits behind a
conversation.

## Durability and resume

A run's durable state is its rows in the workflow tables. Every step records
its input and output, so a run that stopped continues by skipping its
completed steps. When the host starts, it continues the runs it left queued
or running, and settles any schedule whose last run ended before the host
could book its next one.

Execution is at least once: a step interrupted mid-flight runs again. A step
with external effects dedupes on a stable key from `StepContext`: `run_id`,
`step_id` and `attempt`. The framework never invents an idempotency key for
the author. An agent step's request id is built from the run, step and
attempt, so after a restart the step reattaches to its request and continues
it mid loop. A schedule's run id is the schedule's token and a run number, so
firing the same run twice writes one run.

`resume_run` puts a failed or cancelled one-off run back in the queue under
the same run id, and it reruns from the first step that didn't complete. A
completed run is rejected with a `409`, and so is a schedule's run: the next
cron time is its retry. A step may declare `timeout_s`; exceeding it fails
the step. A `dedup_key` admits one queued or running run per workflow and
key, and one open schedule, which makes both safe to start from webhooks.

## The audit trail

`workflow_runs` holds one row per run with its definition, schedule id,
status, input, the output it started from, result, app, policy and origin
session. `workflow_schedules` holds one row per schedule with its cron,
until, status, next due time, run count, failures in a row and last output.
`workflow_steps` holds one row per step with status, input and output
snapshots, the attempt, and the `agent_request_id` for agent steps.
`workflow_step_events` is an append-only lifecycle record, which makes code
steps observable, since a Python function emits no runtime events of its own.

`GET .../runs/{run_id}/events` streams the steps over SSE. In the REPL,
`/workflow run weekly-metrics` runs under the connection's app and policy and
streams the pipeline. `/workflow schedule weekly-metrics --cron 0 9 * * 1`
schedules it instead. `/workflow runs` lists the conversation's schedules and
runs and prints the reports that came back, `/workflow edit` changes a
schedule's cron, end, input or attempts, and `/workflow status`,
`/workflow pause`, `/workflow resume` and `/workflow cancel` take a schedule
id or a run. In conversation, asking the companion to move, pause or stop a
schedule does the same for the schedules that conversation set up. The admin's Runs page lists every run, composed ones included.

## Fan-out

A pipeline is a straight line. Dynamic control flow, such as fan-out over
rows or branching, lives inside a `CodeStep` body, deduped on stable keys
from `StepContext`. Masher's [experiment runner](synthetic-evals.md) works
this way: its execution and judging steps fan out over a durable row ledger
inside a code step. Masher's other built-in workflows, and
[Cortex](cortex.md)'s `cortex-build`, are pipelines on the same layer.
