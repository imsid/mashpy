---
title: Cortex
description: Per-app memory managed by the host. How an app's profile reaches every agent, how the cortex-build workflow builds it from conversations, and how apps edit it.
date: 2026-10-18
author: imsid
tags:
  - internals
  - memory
  - cortex
---

# Cortex

A user tells a concierge agent on Monday that they work at Acme and want distances in kilometres. On Thursday they ask a research agent in the same pool to plan a site visit. The research agent has never seen Monday's session, and its replayed history covers only the current one. Cortex is how it knows about Acme and kilometres anyway: one memory per app, kept by the host and read by every agent in the pool.

[Memory and compaction](memory-and-compaction.md) covers what one session carries forward. Cortex sits above sessions. It holds facts gathered across every agent and every session of an app, and it changes only when a build runs or when the application edits it.

## Turning it on

Cortex is off until a pool asks for it:

```python
pool = (
    HostBuilder()
    .agent(ConciergeAgent(), metadata=concierge_metadata)
    .agent(ResearchAgent(), metadata=research_metadata)
    .enable_cortex(profile_max_chars=4000)
    .build()
)
```

`enable_cortex()` does three things. It records `CortexSettings` on the pool, registers a built-in `cortex-agent`, and registers the `cortex-build` workflow. Every agent process imports the same `build_pool()`, so each one sees the setting when `mash agent serve` builds its runtime.

## Which app

Memory per app needs an app the runtime can trust. Every event names the application that posted it with an `app_id`:

```bash
curl -X POST http://127.0.0.1:8000/api/v1/sessions/s-7/events \
  -H "Content-Type: application/json" \
  -d '{"event_id": "e-1", "host_id": "assistant", "app_id": "concierge-bot",
       "policy_id": "acme", "message": "plan a site visit"}'
```

The host is the trust boundary. The application authenticates to it with the API key and asserts the app, and the host passes `app_id` to the companion's process unchanged. It is stored on the request and on every turn the request saves, and it is never shown to the model. An application that wants separate memory for each of its users posts each user's events under an app id of their own.

The companion's routed requests are where an agent could try to act for another app. The companion starts the routed request through the host's `/h2a` relay, and the relay looks up the parent request before forwarding anything:

```python
# src/mash/api/routes/h2a.py
identity = await store.get_request_identity(str(parent.get("request_id")))
if identity is None:
    return h2a_error(400, "INVALID_PARENT", "parent request not found")
if identity.agent_id != caller:
    return h2a_error(
        403, "FORBIDDEN", f"parent request does not belong to agent '{caller}'"
    )
for key in ("app_id", "policy_id", "policy"):
    if key in body and body.get(key) != getattr(identity, key):
        return h2a_error(
            403, "FORBIDDEN", f"{key} must match the parent request's"
        )
```

The forwarded request gets `identity.app_id`, read from `runtime_request`, which records each request's agent, app and policy from its accepted event. The routed request works for the same app as the companion request that started it.

## What an agent sees

When a request reaches an agent in a Cortex pool, the runtime does two things for that request only.

The `context.load` step appends the app's profile to the system prompt:

```python
# src/mash/runtime/engine/steps.py: load_request_context
cortex = runtime.get_cortex()
if cortex is not None and app_id:
    # Recorded on mash.context_load.end with the rendered prompt, so a
    # recovered request sees the profile the request originally saw.
    system_prompt = append_context_block(
        system_prompt, await cortex.profile_block(app_id)
    )
```

The block opens with `APP MEMORY` and is capped at `profile_max_chars`, with a `[profile truncated]` marker past it. An empty profile adds nothing.

The agent built for each turn also gets `search_cortex`, a read-only tool over the app's entries. The app comes from the request, never from the model's arguments:

```python
# src/mash/agents/cortex/tools.py: CortexReader.search_tool
entries = await store.search_entries(app_id, query, limit=max(1, limit))
```

An `app_id` the model puts in the arguments is ignored, and the tool's output does not include the app id.

These reads run in the agent's process, which holds the database credentials. The agent's code runs in the policy's sandbox, which has no database access. The only way an agent sees memory is the block and the tool, and both are cut to one app.

## The tables

Cortex lives in two tables, from migration `022_app_and_policy.sql`:

- `cortex_app`: one row per app with the `profile`, `built_through` (the `created_at` of the newest turn the last build covered), a `version` that every write increases, and `last_build` (the last build's run id and result).
- `cortex_entry`: the facts behind the profile. Each has a `topic`, `content`, `origin` (`build` or `app`), and `sources`, the agent, session and trace it came from.

The profile is a summary for the prompt. Entries are the detail the tool searches.

## Building a Cortex

Nothing writes Cortex when a request completes. A build runs only when something starts it:

```bash
curl -X POST http://127.0.0.1:8000/api/v1/workflow/cortex-build/run \
  -H "Content-Type: application/json" \
  -d '{"app_id": "concierge-bot", "policy_id": "acme", "input": {"limit": 200}}'
```

`cortex-build` is a three-step workflow on the same layer as [masher's](synthetic-evals.md):

```mermaid
flowchart LR
    T[("memory_turns\nruntime_event_log")] --> C["collect\n(code)"]
    U[("cortex_app\ncortex_entry")] --> C
    C --> K{"new turns?"}
    K -- no --> W["write\n(code)"]
    K -- yes --> A["curate\ncortex-agent"] --> W
    W -->|"one transaction,\nversion check"| U
```

**collect** loads the app's Cortex and its turns since `built_through`. `MemoryStore.list_app_turns` takes turns across every agent and session, oldest first, and leaves out workflow turns and failed requests. In a conversation those are the board's entries, each with the user's own message and the reply of the agent that answered it. For each turn, collect reads the tools it ran from the event log. Arguments come from each `execute_tool.start` event and results from its `execute_tool.end`. It clips messages to 4000 characters, arguments to 500 and results to 1000, keeps 20 tool calls per turn, and stops adding turns at 60000 characters. The rest wait for the next run. Results of `search_cortex` itself are dropped, so memory is never built from memory.

**curate** sends the bundle to `cortex-agent`, a tool-less agent whose structured output is a new `profile`, a list of `upserts` and a list of `deletes`. With no new turns it passes the bundle through and the model never runs. Its prompt tells it to keep facts the user stated or confirmed, merge duplicates, delete build entries the new turns contradict, and cite each entry's sources.

Curate is an orchestration code step that submits one agent request, not an `AgentStep`. An agent step would always call the model, and each step only sees the previous step's output, so `write` would lose the version `collect` read. Curate carries it through in its typed output. The request id is fixed by run and task, so a replayed step reattaches to the same request.

**write** applies the result in one transaction:

```python
# src/mash/agents/cortex/store.py: CortexStore.apply_build
if last_build.get("run_id") == run_id:
    return dict(last_build["result"])
if int(row["version"]) != base_version:
    raise CortexConflictError(
        f"cortex for app '{app_id}' changed since the build read it"
    )
```

The version check makes a build a compare-and-set. If the application edited the app's Cortex while the model was curating, the write raises `CortexConflictError`, the run fails, and a rerun starts from a fresh read. The `last_build` check covers the other side: a write retried after its transaction committed finds its own run id and returns the stored result.

The result reports `turns_covered`, `entries_written`, `entries_deleted` and `remaining`. A caller reruns until `remaining` is 0. Running it when a session ends is enough for most applications.

## What the application controls

The application can read and change an app's Cortex under `/api/v1/cortex/apps/{app_id}`:

| Route | Does |
|---|---|
| `GET /cortex/apps/{app_id}` | Profile, watermark, version, entry count |
| `GET /cortex/apps/{app_id}/entries` | Entries newest first, with `q`, `origin`, `limit`, `after` |
| `POST /cortex/apps/{app_id}/entries` | Create an entry from `topic` and `content` |
| `PATCH /cortex/apps/{app_id}/entries/{entry_id}` | Change an entry's topic or content |
| `DELETE /cortex/apps/{app_id}/entries/{entry_id}` | Delete one entry |
| `DELETE /cortex/apps/{app_id}` | Delete the app's whole Cortex |

An entry the application creates or edits gets `origin: app` and is pinned. Builds see pinned entries as fixed facts in the curator's input, and `apply_build` skips any upsert or delete that targets one. An application that knows a customer's plan from its billing system writes it once, and no build will overwrite it.

The profile has no route. Builds write it from the turns and the entries, pinned ones included, so the application shapes it by editing entries and running a build.

Deletes are permanent for turns already built. The watermark is past them, so the next build does not learn a deleted fact again from the same conversation. Deleting the whole Cortex removes the row and its watermark, and the next build starts from the app's first turn.

## Conversation search follows the app

The same `app_id` also scopes the older runtime tools. `search_conversations` offers scope `session`, the default, and scope `app`, every session of the app with that agent. `get_full_turn_message` returns only the agent's turns in that app. An agent reaches its own app's history and no other app's.

For running a pool with Cortex in production, including the `CORTEX_AGENT_<PROVIDER>_MODEL` setting, see the [deploy guide](how-to-deploy.md).
