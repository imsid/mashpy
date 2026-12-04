---
title: "Lesson 3: Use the CLI and REPL"
description: Talk to the organizer agent in the mash REPL, answer its approvals, work with sessions, and read the trace of a request.
date: 2026-12-03
author: imsid
tags:
  - course
  - cli
---

# Lesson 3: Use the CLI and REPL

The host from [Lesson 2](deploy.md) is running and the CLI is connected to it.
This lesson talks to `organizer` in the REPL, approves and denies its moves,
picks up old sessions, and reads what happened inside a request.

## A first message

Start the REPL from the project folder:

```bash
mash repl
```

Ask what is in the folder:

```text
› what's in my Downloads?
```

The message goes to the host as an event in a new session. The companion reads
it, picks `organizer` from the agents' metadata, and hands the message to it.
`organizer` calls `list_files`, and the REPL prints one line for the finished
tool call, such as `✓ list_files 0.1s`. The model reads the result and
answers with the eight files.

That is one full trip around the loop: model call, tool call, tool result,
model call, reply.

## Approvals

Ask for a cleanup:

```text
› organize my Downloads
```

This time the model calls `Skill` with `organize-downloads` first, as the
prompt told it to, and the folder rules enter the conversation. It calls
`list_files`, and then plans its first `move_file`.

`move_file` has `requires_approval=True`, so the request pauses before the
tool runs and the REPL asks you:

```text
Approve execution of: move_file?
    move_file(src=invoice-march.pdf, dest=Documents/invoice-march.pdf)
❯ Approve
  Deny
  Skip
  View the full call
```

The line under the question is the planned call. `View the full call` prints
its arguments as JSON. If the model plans several moves in one step, the one
question covers all of them and lists each call.

Approve a few. Each approved move happens in `./downloads` on your machine as
it runs:

```bash
ls downloads downloads/Documents
```

Deny one, such as the move of `mystery.bin`. The tool never runs. The model
gets an error result saying the call was denied, and the prompt told it to
leave that file and go on. Its final reply has the table the skill asked for,
with the denied move listed.

The pause is durable. The request waits on the host, not in the REPL, for up
to 300 seconds. If you restart the host while it waits, the request picks up
at the same question.

## Sessions

Everything in the REPL so far is one session: the conversation the companion
and `organizer` both read. A follow-up uses it:

```text
› put mystery.bin in Other after all
```

`organizer` knows which file you mean and that you denied the move before,
because the earlier messages are in the session.

`/new` starts a new session, with no history:

```text
› /new
› what did you move last time?
```

The new session starts with no messages, so the earlier moves are not in the
model's context. The agent can still find out. It can call `list_files` and
see the folders it made, because the files live on disk. Mash also gives every
agent a `search_conversations` tool, which searches the agent's earlier turns
in this session or, with `scope` set to `app`, in every session of the app.
The detail view in the next section shows which one it used.

Leave the REPL with `/exit`, then look at your sessions from the shell:

```bash
mash sessions
mash history --session-id <id>
```

`mash sessions` lists the app's sessions, and `mash history` prints one
session's turns. Pick a session back up in the REPL:

```bash
mash repl --continue      # the most recent session
mash repl --resume        # choose one from a list
```

A resumed session replays as it ran: your messages, the tool calls, the
approval questions with the answers you gave, and the replies.

For one message without the REPL, use `mash run`:

```bash
mash run "how many files are in my Downloads folder?"
```

It prints the answer and exits. A message that needs an approval cannot be
answered there, so `mash run` cancels it and exits with status 2. The same
happens when the companion can't tell which agent a message is for, and asks
you to pick one. "how many files are in Documents?" can get that question,
because the metadata talks about the Downloads folder. Start a message with
`@organizer` to send it straight to the agent without routing, in `mash run`
or in the REPL:

```bash
mash run "@organizer how many files are in Documents?"
```

## Reading a trace

Each message to the host makes two requests. The companion's request is short:
it loads the session and makes one model call to pick an agent. The request it
routes to `organizer` is where the loop runs, and its `parent_request_id`
names the companion's request. Every request writes its events to a log in
Postgres, and a trace is that log read back as a tree of timed steps.

### The detail view in the REPL

Press Ctrl-O to switch the REPL to the detail level, then send another
message:

```text
› organize my Downloads again and tell me what's left at the top level
```

The detail level adds one line per model step with its action, tokens and
time, prints each tool's result, and ends the request with a totals line:

```text
  step 2 · Skill · 1.5k in / 17 out / 134 reasoning · 4.1s
   ✓ Skill(name=organize-downloads)
    {"base_path": "/opt/app/organizer/skills/organize-downloads", ...
  step 3 · list_files · 2.0k in / 10 out / 246 reasoning · 3.8s
   ✓ list_files
    Archives/archive.zip 0 bytes Documents/budget.xlsx 0 bytes ...
  step 4 · finish · 2.3k in / 159 out / 293 reasoning · 5.1s
   4 steps · 2 tools · 6.7k tokens · 15s
```

Read down the lines and you are reading the loop: the model asks for `Skill`,
the skill's text comes back, the model asks for `list_files`, the file list
comes back, and a step ends with `finish` when the model replies instead of
calling a tool. The `in` count grows each step, because every model call
carries the whole conversation so far, tool results included. Press Ctrl-O
again to go back.

`/usage` shows the tokens the session used, one row for the companion and one
for `organizer`, with input, output and cached tokens.

### The admin dashboard

The host serves an admin dashboard at
[http://127.0.0.1:8000/admin](http://127.0.0.1:8000/admin). Sign in with
`MASH_API_KEY` from `.env`. Under Logs, pick `organizer` and open one of its
requests. The trace drawer shows summary tiles, the conversation as the model
saw it, and the request's spans:

```text
invoke_agent organizer
├── mash.cold_start
├── mash.context_load
├── mash.step 0
│   ├── chat gemini-3.5-flash
│   └── execute_tool Skill
├── mash.step 1
│   ├── chat gemini-3.5-flash
│   └── execute_tool list_files
├── mash.step 2
│   ├── chat gemini-3.5-flash
│   ├── mash.interaction approval
│   └── execute_tool move_file
...
└── mash.step N
    └── chat gemini-3.5-flash   the final reply
```

Each `mash.step` is one turn of the loop: a `chat` span for the model call,
then an `execute_tool` span for each tool it called. A step whose tool needed
approval has a `mash.interaction approval` span, and its length is how long
you took to answer. Click a span to see its attributes, such as the model and
token counts on a `chat` span.

The companion's request is under the `companion` agent in the same view: a
context load and one `chat` span for the routing call.

## What you built

The `organizer` agent is a prompt, two tools, a skill and a provider, written
in one spec. Mash runs the loop around it, pauses it for approvals, keeps its
sessions in Postgres and records every step as a trace. To go further, the
[Human-in-the-Loop](../posts/human-in-the-loop.md),
[Skills](../posts/skills-on-demand.md) and
[Reading a Trace](../posts/reading-a-trace.md) posts cover each part in more
depth, and [How to Deploy a Mash Host](../posts/how-to-deploy.md) covers
running a host on a server.
