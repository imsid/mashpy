---
title: Shared Board
description: How a conversation's context is shared by every agent in it. One entry per request, the whole board since its last summary at context load, two tools for older entries, and one summary written by the companion.
date: 2026-11-28
author: imsid
tags:
  - architecture
  - memory
---

# Shared Board

The shared board is the record of a conversation that every agent in it reads.
It has one entry per request, with the user's message, the final reply and the
agent that wrote it. An agent that takes a message reads the board first, so it
knows what was said before, including what other agents answered.

This post covers what an entry holds, what a request reads from the board, how
agents look up older entries, and how the board is summarized when it gets
long.

## Entries

A conversation's board is the session's rows in `memory_turns`, numbered by
`seq`. Every request the companion routes writes one entry when it commits:
the user's message, the final reply, and the agent that wrote it as the
author. The workflow manager's turns are entries like any agent's: the run it
started, and its report when the run's exit event comes back, with the exit
line as the message. When the companion answers a message itself, its answer
is an entry authored by `companion`.

Tool calls, tool results and thinking stay in each request's event log. The
board holds what was said. If one agent runs a query and replies with the
result, the other agents can read the reply, and the query stays in the first
agent's log.

A request that fails leaves an entry too. It has the user's message, no
reply, and the error code and message in its metadata. The next request sees
it in a `<failed_request>` block before the new message, so a user's
`try again` refers to something.

So does a request the user cancels. The next request sees the message in a
`<cancelled_request>` block, which says that the user stopped it, that some of
its work may be done, and not to go on with it unless asked. An event
cancelled while still queued leaves no entry, since no agent saw it.

When several agents work on one message, each writes its own entry. Only the
first shows the message to later readers. The others are labelled `same
request, next step` and show the agent's part, so the message doesn't read as
asked twice.

Each entry records two sizes:

- `tokens`: the request's context size, as its provider reported it for its
  last model call, cached input included, plus its output.
- `board_tokens`: the board's size since its last summary, this entry
  included. It is the previous entry's `board_tokens` plus this entry's
  `tokens`, so the size check reads one row.

```sql
-- src/mash/storage/migrations/001_baseline.sql (trimmed)
CREATE TABLE memory_turns (
    ...
    seq             BIGINT NOT NULL,
    tokens          BIGINT NOT NULL DEFAULT 0,
    board_tokens    BIGINT NOT NULL DEFAULT 0
);

CREATE UNIQUE INDEX idx_memory_turns_session_seq
    ON memory_turns (session_id, seq);
```

The unique index holds because [one event runs at a time per
session](events-and-sessions.md#one-event-at-a-time).

## What a routed request reads

When a routed request loads its context, it reads the latest summary entry and
every entry after it, in full. There is no turn window. Each entry goes in as a
user message headed by its number and author, followed by the reply. Here an
agent called `analyst` has answered two questions about a product's churn:

```text
[entry 1 · analyst]
pull last week's churn
analyst: Churn was 2.1% last week, up from 1.8%.

[entry 2 · analyst]
break it down by plan
analyst: Pro 1.2%, Team 3.4%.
```

Labels go only in user messages, so the model does not copy them into its own
replies. If the next message goes to a different agent, its request starts from
its own system prompt, these entries, and the new message.

```mermaid
flowchart LR
    subgraph board ["board: memory_turns of the session"]
        E1["entry 1\nanalyst"] --- E2["entry 2\nanalyst"] --- E3["…"] --- S["entry 40\nsummary"] --- E41["entry 41\nresearcher"] --- E42["entry 42\nanalyst"]
    end
    subgraph ctx ["context of the next routed request"]
        S2["summary"] --> E41b["entry 41"] --> E42b["entry 42"] --> M["new message"]
    end
    S -.-> S2
    E41 -.-> E41b
    E42 -.-> E42b
```

The context load records the number of the last entry it read as
`board.up_to` on `mash.context_load.end`. A request recovered after a crash
reads the board up to that number, so it rebuilds the context it first saw
even if other entries landed while it was down.

The companion reads the same board, as the same messages, after its system
prompt. That is how a follow-up finds the agent that wrote the entry it
follows.

## Older entries

A routed request also gets two tools over its own session. Neither takes a
session id, so an agent reads only its own conversation's board:

- `read_board(after=, before=, limit=)` returns entries by number, in full,
  including those before the latest summary. It returns 20 by default and at
  most 50.
- `search_board(query)` returns the entries with any word of the query, those
  with the most first, with their number, author
  and a snippet, from the full-text indexes on the message columns.

The summary names entries by number, so an agent that needs the detail behind
a line of the summary opens that entry with `read_board`. Neither tool reads
another request's event log.

## The summary

Only the companion compacts. After each turn ends, the host checks the
board's last entry:

```python
# src/mash/memory/board.py: compact_board (trimmed)
last = await store.last_entry(session_id)
if last is None or (last.get("metadata") or {}).get("type") == BOARD_SUMMARY:
    return None
if reason != "manual" and (threshold <= 0 or int(last["board_tokens"]) < threshold):
    return None
```

The threshold is the companion's `compaction_token_threshold`, 100,000
tokens. Past it, the companion summarizes the previous summary and every
entry after it with its own model, at temperature zero, and appends the
summary as the next entry. Its label is `[entry N · companion · summary of
the entries before it]`, and its metadata records the range it covers.
`board_tokens` starts again from the summary's output tokens. The next routed
request reads the summary and the entries after it.

The summary prompt asks for which agent did what, with entry numbers; key
decisions, results, constraints and open questions; the user's preferences
and goals; and the names, paths, links and ids the user may come back to,
kept exactly.

`/compact` in the REPL, or
`POST /api/v1/agent/companion/sessions/{session_id}/compact`, writes the
summary on demand, which helps when a conversation finishes one phase and
starts another. Other agents keep no history of their own, so the same route
on them returns `400 INVALID_REQUEST`.

## Requests outside a conversation

A request the companion did not route has no board. A workflow's agent step
is the common case: it starts from its system prompt and its message, which
carries the step's input as JSON, and each run is self-contained. The step's
request still writes a turn in its own session, which is how
[Cortex](cortex.md) and the trace tools find it, but no
conversation reads it.

## Signals

Every entry also carries signals: small structured values collected when the
request commits, such as token counts and tool activity. They are stored per
turn in `memory_signals`, and the definitions come from the runtime:

```text
GET /api/v1/agent/analyst/sessions/{session_id}/signals

definitions: { "tokens.total": {...}, "tools.invocations": {...}, ... }
turns: [ { "turn_id": "…", "created_at": …, "signals": {"tokens.total": 8412, ...} } ]
```

Signals answer questions across sessions, such as which conversations used the
most tokens, with a query over rows.

A board covers one session, and a new session starts with an empty one.
[Cortex](cortex.md) covers memory across sessions.
