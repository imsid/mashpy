---
title: Memory and Compaction
description: How a conversation's history becomes the next request's context. The board, its one summary, compaction by context size, and the signals that make sessions queryable.
date: 2026-06-10
author: imsid
tags:
  - internals
  - memory
---

# Memory and Compaction

A session that runs for weeks accumulates hundreds of turns, while the model's context window and your token budget stay fixed. Mash's memory layer is the set of rules for deciding what the next request actually sees. In a conversation that is the board: every final entry since the latest summary, and the summary itself, written once the board gets large. Per-turn signals sit beside it.

## What context loading actually loads

The `context.load` step from [the durable loop post](durable-agent-loop.md) builds the request's context from the system prompt, the message, and for a request the companion routed, the conversation's board. The board is the session's turns in `seq` order. The memory store reads the latest summary entry and every entry after it:

```sql
-- memory_turns, read_board(session_id)
WITH summary AS (
    SELECT seq FROM memory_turns
    WHERE session_id = %s AND metadata ->> 'type' = 'summary'
    ORDER BY seq DESC LIMIT 1
)
SELECT ... FROM memory_turns
WHERE session_id = %s AND seq >= COALESCE((SELECT seq FROM summary), 0)
ORDER BY seq ASC
```

There is no turn window. Every entry after the summary goes in, in full, each as a user message headed with its number and author, then its reply:

```text
[entry 3 · research]
compare the two vendors
research: Vendor A is cheaper per seat; vendor B includes support.
```

An entry is one request's final record: the user's message, the reply and the agent that wrote it. Tool calls and their results stay in the request's event log, so an agent continuing a conversation sees what was said, and reads files or runs commands again when it needs the detail. A failed request leaves an entry with no reply, and its message and error go in a `<failed_request>` block before the next user message, so "try again" refers to it.

The context load records the last entry it read as `board.up_to`. A request recovered after a crash reads the board up to that number, so entries written while it was down do not change what it sees.

A request outside a conversation starts from its system prompt and its message. A workflow's agent step is the common case: the step's input is in its message, and each run is self-contained.

```mermaid
flowchart LR
    subgraph store ["board (memory_turns of the session)"]
        T1["entry 1"] --- T2["entry 2"] --- T3["…"] --- S["entry 47\nsummary"] --- T48["entry 48"] --- T49["entry 49"]
    end
    subgraph ctx ["context for the next routed request"]
        S2["summary"] --> T48b["entry 48"] --> T49b["entry 49"]
    end
    S -.-> S2
    T48 -.-> T48b
    T49 -.-> T49b
```

## Compaction: who writes the summary

The summary comes from compaction, and only the companion compacts. Each entry records `tokens`, the size of the context its request's last model call read and wrote: all of its input, cached included, plus its output. Each provider reports it, since they differ in whether their input count includes cached input (Anthropic's does not). Each entry also records `board_tokens`, the board's size since its last summary, so the check reads one row:

```python
# src/mash/memory/board.py: compact_board (trimmed)
last = await store.last_entry(session_id)
if last is None or (last.get("metadata") or {}).get("type") == BOARD_SUMMARY:
    return None
if reason != "manual" and (threshold <= 0 or int(last["board_tokens"]) < threshold):
    return None
```

The companion runs this check as its request starts, before it classifies the message. Past the threshold, it summarizes the previous summary and every entry after it with its own model, and appends the summary as the next entry, authored by `companion`, with the range it covers. `board_tokens` starts again from the summary's size. The next routed request starts from that summary.

Manually: `/compact` in the REPL, or `POST /api/v1/agent/companion/sessions/{session_id}/compact`, writes the summary on demand. This is useful when a conversation just finished a phase and the detail won't matter again. Other agents keep no history, so the same route on them returns `400 INVALID_REQUEST`.

The knobs live in the companion's `AgentConfig`:

| Field | Default | Meaning |
|---|---|---|
| `compaction_token_threshold` | `100_000` | the board size that triggers a summary (`0` turns it off) |
| `compaction_temperature` | `0.0` | sampling for the summary call |

Summaries are generated at temperature zero because they are records, not prose. The summarization prompt asks for which agent did what, with entry numbers, so a reader can open an entry in full, plus decisions, constraints, open questions, user preferences, and the names, paths and ids the user may come back to. Compaction is lossy; [the runtime store post](persistence-store.md) covered why memory can afford that and the event log can't. The entries before a summary stay in the store, and there's a path back to them.

## Signals

Every persisted turn carries **signals**, small structured values collected when the run completes: token counts, tool activity, and whatever the runtime's signal collectors compute. They're stored per turn, alongside the message text:

```text
GET /api/v1/agent/pilot/sessions/s1/signals

definitions: { "tokens.total": {...}, "tools.invocations": {...}, ... }
turns: [ { "turn_id": "…", "created_at": …, "signals": {"tokens.total": 8412, ...} } ]
```

Signal values are persisted rows, while signal definitions are runtime-owned metadata returned alongside them, so readers always interpret values against the exact signal set the runtime computes. Signals are how you ask operational questions across sessions ("which sessions burned the most tokens," "where did tool errors cluster") with a query over structured rows instead of a pass over transcripts.

## Search: the path back

Bounded context means the agent's working memory forgets things that the store still has. A routed request gets two board tools over its own session: `read_board` returns entries by number in full, including those before the latest summary, and `search_board` finds entries by keyword with their number, author and a snippet. Two runtime tools, registered on hosted agents, reach further:

- `search_conversations` runs keyword search over the agent's stored turns (Postgres full-text on the message columns), in this session or in every session of the app, and returns ranked previews with turn ids.
- `get_full_turn_message` expands a hit into the complete turn text.

The two-step shape follows the same economics as [skills](skills-on-demand.md): previews are cheap to put in front of the model, so it sees those first and pays for full text only on the turns it chooses. A user can ask "what did we decide about the schema migration last month?" and the agent can answer from entries that were summarized away fifty entries ago.

## Scoping

The board belongs to a conversation. Every agent the companion routes to in a session reads the same board and writes its own entries to it, and the same agent in another session reads that session's board. Search is scoped by agent and app: every request carries the `app_id` of the application that posted its event, and `search_conversations` reaches that agent's turns in the app and no further. The next post covers the part that sits between: a host with several agents, each in its own process, and the built-in companion that picks one for each message.

*Next: [Composing Agents Under One Host](composing-agents.md).*
