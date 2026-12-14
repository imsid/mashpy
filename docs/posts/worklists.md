---
title: Worklists
description: A key/value log an agent keeps in its sandbox folder for one long-running or goal-oriented job. What it holds, the jobs it fits, how an agent uses it across turns and sessions, and how tool arguments read from it.
date: 2026-12-13
author: imsid
tags:
  - architecture
  - sandbox
  - worklists
---

# Worklists

A finance agent was asked to review 146 transactions with its user. The
review ran over five turns. The user answered a few dozen rows at a time, and
the agent wrote its decisions into its replies. On the last turn it had to
save everything, so it rebuilt every decision from the earlier replies and
tried to type all 146 into one save call. The first attempt hit the
output-token limit. The next two came back as empty replies. Nothing was
saved.

The agent needed to write each decision down when it was made, and the save
call needed to take those decisions as they were written. Worklists were added
to Mash for this case.

This post covers what a worklist is, the jobs it fits, how an agent uses one,
and what the tools do underneath. The running example is the Slack bot from
the [architecture overview](architecture-overview.md): Alice asks the
`analyst` agent in `#growth` to tag last month's 40 churned accounts with a
reason, ten at a time.

## What a worklist is

A worklist is a key/value log an agent keeps for one job. It is a folder in
the agent's sandbox folder, under the policy's sandbox:

```
/home/agent/workspaces/analyst/worklists/
  oct-churn-review/
    manifest.json
    log.jsonl
```

`manifest.json` is written when the worklist is created. The model gives the
name and a one-line goal, and Mash fills in the rest from the request:

```json
{
  "name": "oct-churn-review",
  "goal": "Tag October's 40 churned accounts with a churn reason, with Alice",
  "agent_id": "analyst",
  "app_id": "growth",
  "policy_id": "growth",
  "session_id": "slack:C42:1731864100.0001",
  "request_id": "7c9e1f0a-…",
  "created_ts": "2026-11-02T17:04:11Z",
  "updated_ts": "2026-11-02T17:31:52Z"
}
```

`log.jsonl` gets one line per write:

```
{"key": "plan", "value": "4 batches of 10, ordered by MRR", "updated_ts": "2026-11-02T17:04:12Z"}
{"key": "tag:acct_1042", "value": {"account": "acct_1042", "reason": "price"}, "updated_ts": "2026-11-02T17:09:40Z"}
{"key": "tag:acct_1077", "value": {"account": "acct_1077", "reason": "missing SSO"}, "updated_ts": "2026-11-02T17:09:40Z"}
{"key": "batch", "value": 2, "updated_ts": "2026-11-02T17:31:52Z"}
```

The current value of a key is its last line. A null value removes the key.
Mash gives keys and values no meaning. The value can be any JSON, and the
model decides what goes in it.

The agent works with the log through five tools:

| Tool | What it does |
| --- | --- |
| `worklist_create(name, goal)` | Makes the folder and writes the manifest. Fails if the name is taken. |
| `worklist_put(name, entries)` | Appends `{key, value}` entries to the log. |
| `worklist_get(name, keys?, prefix?, limit?, offset?, keys_only?)` | Returns current values for the keys asked for, the keys under a prefix, or all keys, 100 at a time unless `limit` says otherwise. `keys_only` returns just the keys. |
| `worklist_list()` | Returns each worklist's name, goal, times and number of keys. |
| `worklist_remove(name)` | Deletes the folder. |

An agent gets these tools on any request that has a sandbox. The
[policies post](policies-sandbox-browser.md) covers when a request has one.

## Where worklists fit

A worklist fits a job that runs longer than one reply, where something has to
be written down along the way:

- A review the user works through in batches, like Alice's 40 accounts or the
  146 transactions. Each batch's decisions are written as they are made.
- A job that outlives its conversation. A worklist belongs to the policy's
  sandbox, so a new Slack thread under policy `growth` can find a job started
  in another thread and carry on.
- A build or migration with many steps. Steps that are done and steps that
  are left both live in the log, and a failed turn resumes from the last one
  written.
- Values gathered over many turns that one tool call needs at the end, such
  as all 40 tags going to a `save_tags` tool.

Other kinds of context live elsewhere in Mash. What was said in the
conversation is on the [shared board](shared-board.md), and every agent in
the conversation reads it. What the app knows about its users across sessions
is in [Cortex](cortex.md). A worklist holds the state of one job, written by
the agent doing it.

## Using a worklist

Every request with a sandbox gets one line in its system prompt, after the
agent's own prompt:

```python
# src/mash/tools/worklist.py
WORKLIST_PROMPT = (
    "For long-running or goal-oriented requests, and reviews that span turns, keep a "
    "worklist as your todo list: check worklist_list for one already started, and "
    "record the goal, steps and decisions as you go."
)
```

On Alice's first message, the analyst checks `worklist_list`, finds nothing
for this job, and creates `oct-churn-review` with the goal and a plan. It
shows her the first ten accounts. When she answers, it writes the ten tags in
one `worklist_put`. Each put is on disk when it returns, so a turn that fails
later loses nothing already written.

Two turns later Alice opens a new thread and writes "let's finish the churn
tags". The analyst's request in that thread runs under the same policy, so
`worklist_list` shows `oct-churn-review` with 20 keys. The analyst reads the
plan and the batch number with `worklist_get` and starts on batch three.

The key names are up to the model. The analyst uses `tag:<account_id>` for
the tags and plain keys for the plan and the batch number. A different job
might keep one key per step, or a single key it rewrites. The tool
descriptions say that a value can be any JSON and that null removes a key.
They also say how to store items that another tool will take: one key per
item under a shared prefix, so a reference can pass them (next section).

The files are ordinary files in the agent's folder, so `run_code` can read
them like any others. If Alice wants a count of reasons before saving, the
analyst can read `log.jsonl` in Python and answer from the result, without
pulling all 40 tags into its context.

When the job is done, the model calls `worklist_remove`.

## Passing recorded values to a tool

Once all 40 accounts are tagged, the analyst calls its `save_tags` tool. It
doesn't type the 40 tags into the call. It gives the argument a reference:

```json
{"tags": {"$worklist": {"name": "oct-churn-review", "prefix": "tag:"}}}
```

A `$worklist` reference becomes the list of current values whose keys start
with `prefix`, sorted by key. `offset` and `limit` are optional and cut that
list, so a tool that takes 25 at a time can be called with `"limit": 25` and
then with `"offset": 25`. Only the values are passed, so the analyst put the
account id inside each value, and gave each value the shape `save_tags`
takes for one tag. A value that holds many tags would reach `save_tags` as a
list of lists.

The model writes a few dozen tokens no matter how many values the reference
fills in, and the values come from the log exactly as they were written.

The same step takes a file. If the analyst builds the 40 tags with code, it
writes them to `tags.jsonl`, one tag per line, and calls
`save_tags(tags={"$file": "tags.jsonl"})`. A `.json` file becomes its value
and a `.jsonl` file the list of its lines. A `$file` reference also works for
`worklist_put`: `entries={"$file": "entries.jsonl"}` writes entries built
by code without the model typing them.

## What happens underneath

The worklist tools run one fixed Python script in the sandbox. Each call goes
from the agent process to the host's `/sandbox` relay, the same route as
`run_code`, with the request id and the operation on stdin. The host runs the
script in the request's policy sandbox, as the agent's uid, in its folder
`/home/agent/workspaces/<agent_id>`. The sandbox daemon and image have no
code of their own for worklists.

Two requests under the same policy can write to the same worklist, for
example from two Slack threads. A put holds a `flock` on the worklist's
`.lock` file while it appends, and syncs the log before it returns, so puts
never interleave. After a put, if the log has at least 100 lines and more
than four times as many lines as live keys, the script rewrites it with only
the live keys.

The runtime fills in `$worklist` references in the engine
(`runtime/engine/steps.py`) when the model returns tool calls, before it
records the step on `chat.end`:

```mermaid
sequenceDiagram
    participant M as Model
    participant E as Engine
    participant S as Sandbox
    participant A as Alice
    M->>E: save_tags(tags = $worklist oct-churn-review, tag:)
    E->>S: read current values under tag:
    S-->>E: 40 values, sorted by key
    E->>E: record the step on chat.end, with the values
    E->>A: approval for save_tags, showing the 40 tags
    A-->>E: approve
    E->>E: execute_tool.start with the values
```

Recording the filled-in arguments on `chat.end` means three things. An
approval for `save_tags` is about the 40 tags: the call's preview is made
from them, and the full call shows each one. `execute_tool.start` holds
the values the tool ran with. A request recovered after a crash runs the tool
with the same values, read from the event log, even if the worklist changed
since. The model's own message in the transcript keeps the short reference,
so the values don't take up its context twice.

A reference that names no worklist, or whose prefix matches no key, becomes
an error result for that one call, and the tool doesn't run. The model sees
the error on its next step.

Worklists that sit unused are cleaned up. Every worklist call first deletes
the agent's worklists whose `updated_ts` is older than the spec's
`worklist_retention_days()`, 30 by default.

Each put in a worklist is durable on its own. The next post covers how the
request around those calls is durable too: the event log every step is
written to, and how a request resumes from it.

*Next: [Durable Agent Loop](durable-agent-loop.md).*
