---
title: Workflows
description: A Mash workflow is an ordered pipeline of typed steps. A run stores the steps it executes, repeats them on a schedule until its last step says done, and reports back to the conversation that started it.
date: 2026-12-03
author: imsid
tags:
  - architecture
  - workflows
---

# Workflows

Every Monday the `#growth` channel gets a digest of last week's numbers:
signups, churn, churn by plan, and a few lines on what moved. Pulling the
numbers is a fixed query and should run exactly as written. Writing the
summary needs a model. A scheduler starts it at 9am, and sometimes Alice asks
for it in a thread for an older week.

On Tuesday Carol asks the bot to watch a competitor's team plan price every
hour today and tell her if it drops below $20. Nobody wrote code for that.
The companion writes the workflow from the host's agents, starts it, and the
run reports back to her thread when it ends.

Both are workflows: an ordered pipeline of typed steps, run durably, once or
on a schedule.

## Steps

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

The engine runs every tick, resume and recovery from this definition, so a run
that spans a deploy keeps the steps it started with. The registry is read only
to find the Python behind a code reference; a run whose code step is gone
fails when the host starts it. `validate_definition` checks every definition
before its run starts, registered or composed: step ids, agent ids on the
host, code references, JSON schemas, adjacent steps fitting, and a `done`
field on a scheduled run's last step.

## Agent steps

The analyst's request for the `digest` step gets a JSON message:

```json
{
  "workflow_id": "weekly-metrics",
  "workflow_run_id": "mw:…",
  "tick": 0,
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
the browser handoff are removed before the loop starts. The analyst's
`run_query` needs approval, so it isn't available in a step; the `pull` code
step runs the query instead. A site that needs a sign-in is signed in to
beforehand, in a conversation, and the run uses that browser profile.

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

## Schedules and ticks

A run repeats its steps once per tick. `start_run` takes an optional
`schedule`, `{"every": seconds, "expires_at": epoch seconds}`, with `every` at
least five minutes and `expires_at` at most 24 hours away. Without one the run
ticks once.

```mermaid
stateDiagram-v2
    [*] --> queued: start_run
    queued --> running: first tick
    running --> waiting: last step done=false
    waiting --> running: next_tick_at
    running --> completed: done=true, or no schedule
    waiting --> expired: past expires_at
    running --> failed: a step runs out of attempts
    waiting --> cancelled: cancel_run
    running --> cancelled: cancel_run, at the next step
    completed --> [*]: exit event
    expired --> [*]: exit event
    failed --> [*]: exit event
    cancelled --> [*]: exit event
```

After each tick the last step's output decides. `done: true` completes the
run. Otherwise it waits with `next_tick_at = now + every`, or expires when the
next tick would fall past `expires_at`. A tick's first step sees the previous
tick's last output merged over `workflow_input`, so a watch can carry what it
saw last time. `ctx.tick` and the agent step's `tick` say which tick it is.

`max_attempts`, 1 to 5, is how many tries each step gets. When a step runs
out, the tick fails and the run exits `failed`. Every ended run has an
`exit_reason`: `done`, `expired`, `failed` or `cancelled`. The host runs at
most 8 ticks at a time, and a waiting run holds no slot; a scheduler loop
starts each waiting run's tick when it is due.

## Composed workflows

Carol's price watch has no registered workflow. The
[companion](companion.md) classifies her message as `compose` and makes one
structured output call that writes the workflow from the host's agents, its
registered code steps and sandbox code. For her message it writes two steps
and a schedule:

- an agent step on `researcher`, with the instruction to find the team plan's
  current price, and an output schema with `price`;
- a sandbox step that compares `price` with 20 and outputs `done`;
- `every_seconds` 3600, `expires_in_seconds` until the end of the day.

The companion checks the definition with `validate_definition`, retries once
with the error if it fails, asks Carol for any input it could not fill, and
starts the run through the host relay under her event's app and policy. The
workflow id is a slug such as `composed-team-price-watch`. A composed workflow
runs without being registered, and the run reads, cancel and resume work for
it as for a registered one. It never contains host code beyond references to
code steps the app registered.

## Exit events

A run started with an `origin_session_id` reports back to that session. The
companion sets it to the conversation it started the run from. When the run
ends, for any reason, the host posts an event there:

```json
{
  "event_id": "run:mw:…:exit",
  "source": "workflow",
  "message": "Workflow 'composed-team-price-watch' run mw:… exited: done. Last output: {\"done\": true, \"price\": 18}",
  "metadata": {"run_id": "mw:…", "exit_reason": "done", "input": {...},
               "schedule": {...}, "output": {"done": true, "price": 18}}
}
```

The event id makes a second post a no-op. The event queues behind whatever
runs in the thread, and the companion writes Carol a report from it and the
board: the price dropped to $18 at the fourth check. The report goes on the
board, so her next message can follow up on it.
[Events and sessions](events-and-sessions.md) covers how the bot sees an
event it didn't post.

## App and policy

A run acts for an app under a policy:

```bash
curl -X POST http://127.0.0.1:8000/api/v1/workflow/weekly-metrics/run \
  -H "Content-Type: application/json" \
  -d '{"app_id": "growth", "policy_id": "growth", "input": {"week_start": "2026-11-16"}}'
```

Both are required when the workflow submits agent requests or uses the
sandbox. The run stores them with a snapshot of the policy, and every step
runs under them. `StepContext.app_id`, `.policy_id` and `.policy` expose them
to code steps. A run takes no session queue, so the Monday digest never waits
behind a thread.

## Durability and resume

A run's durable state is its rows in the workflow tables. Every step records
its input and output per tick, so a tick that stopped continues by skipping
its completed steps. When the host starts, it continues the runs it left
queued or running.

Execution is at least once: a step interrupted mid-flight runs again. A step
with external effects dedupes on a stable key from `StepContext`: `run_id`,
`tick`, `step_id` and `attempt`. The framework never invents an idempotency
key for the author. An agent step's request id is built from the run, tick,
step and attempt, so after a restart the step reattaches to its request and
continues it mid loop.

`resume_run` puts a failed or cancelled run back in the queue under the same
run id, and it reruns its tick from the first step that didn't complete. A
completed or expired run is rejected with a `409`. A step may declare
`timeout_s`; exceeding it fails the step. A `dedup_key` admits one queued,
running or waiting run per workflow and key, which makes runs safe to fire
from schedulers and webhooks.

## The audit trail

`workflow_runs` holds one row per run with its definition, schedule, tick,
status, exit reason, input, result, app, policy and origin session.
`workflow_steps` holds one row per tick and step with status, input and output
snapshots, the attempt, and the `agent_request_id` for agent steps.
`workflow_step_events` is an append-only lifecycle record, which makes code
steps observable, since a Python function emits no runtime events of its own.

`GET .../runs/{run_id}/events` streams the steps over SSE. In the REPL,
`/workflow run weekly-metrics` runs under the connection's app and policy and
streams the pipeline; `--every 1h --for 8h` schedules it instead.
`/workflow runs` lists the conversation's runs and prints the reports of the
ones that ended, and `/workflow status`, `/workflow resume` and
`/workflow cancel` cover the rest. The admin's Runs page lists every run,
composed ones included.

## Fan-out

A pipeline is a straight line. Dynamic control flow, such as fan-out over
rows or branching, lives inside a `CodeStep` body, deduped on stable keys
from `StepContext`. Masher's [experiment runner](synthetic-evals.md) works
this way: its execution and judging steps fan out over a durable row ledger
inside a code step. Masher's other built-in workflows, and
[Cortex](cortex.md)'s `cortex-build`, are pipelines on the same layer.

That ends the architecture series. The next posts cover what an agent is
built from, starting with the contract every model provider speaks.

*Next: [One LLM Contract](one-llm-contract.md).*
