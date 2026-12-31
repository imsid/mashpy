# Cortex

`src/mash/agents/cortex` is Mash's per-app memory. The host keeps one Cortex
per app in Postgres, shared by every agent on the host and built from every
session in the app. A host turns it on
with `HostBuilder().enable_cortex(profile_max_chars=4000)`.

- `models.py`: `CortexSettings`, `CortexEntry`, `CortexSnapshot`,
  `CortexAppInfo`, `EntryChange`, `CortexConflictError`.
- `store.py`: `CortexStore` over `cortex_app` and `cortex_entry`
  (in the schema baseline `001_baseline.sql`). It opens its own pool and uses an
  in-memory backend for the `postgresql://test/runtime` sentinel. Every write
  bumps `cortex_app.version`.
- `tools.py`: `CortexReader`, the profile block and `search_cortex`.
- `spec.py`: `CortexAgentSpec`, agent id `cortex-agent`.
- `workflows.py`: the `cortex-build` workflow.
- `context.py`: `CortexRuntimeContext`, the host, settings and store the
  workflow steps and API routes share on the host.
- `routes.py`: the Cortex API router.

## Tables

`cortex_app` has one row per app: `profile`, `built_through` (the
`created_at` of the newest turn the last build covered), `version`, and
`last_build` (the last build's run id and result). `cortex_entry` holds the
facts behind the profile: `topic`, `content`, `origin` (`build` or `app`) and
`sources` (the agent, session and trace each fact came from). Deleting the
app row deletes its entries.

## Reads in agent processes

`build_agent_server` gives each runtime a `CortexReader` when the host
enables Cortex. Reads run in the agent's process, which holds the database
credentials; agents' code runs in the policy's sandbox, which has no route to
the database.

On every request, for the request's app:

- `context.load` appends an `APP MEMORY` block with the profile, capped
  at `profile_max_chars` with a `[profile truncated]` marker. It reads inside
  the checkpointed step, so a replay sees the profile the request saw.
- The companion's system prompt ends with the same block, without the pointer
  to `search_cortex`, since it has no tools. A companion with a decider leaves
  the profile out of its decision request, so with the default `decide` the
  profile changes nothing there.
- The turn agent gets `search_cortex(query, limit)`, which returns the app's
  entries with any word of the query, those with the most of its words first.
  Words match by their English stem, and stop words are ignored. The app comes from the request; an
  `app_id` in the arguments is ignored, and the output does not include it.

The `/h2a` relay copies the companion request's `app_id` onto the request it
routes to, so the routed agent reads the same app. Everything in an app can read every
conversation in it this way; separate memory means separate apps.

## `cortex-build`

```text
collect (code) -> curate (code: cortex-agent) -> write (code)
```

A run builds the Cortex of the app it acts for. `workflow_input`
(`CortexBuildInput`): `limit` (turns per run, default 200, max 1000). Run it
on demand: `POST /api/v1/workflow/cortex-build/run` with
`{"app_id": "slack-bot", "policy_id": "acme-ws", "input": {"limit": 200}}`;
`cortex-agent` runs under the policy.

- **collect** loads the app's Cortex and its turns after `built_through`
  from `MemoryStore.list_app_turns`: across agents and sessions, oldest first, without
  workflow, child, failed-request or cancelled-request turns, or turns that report a run's exit. Each turn
  carries the user's answers to `AskUser` with their questions, however many tools the turn
  ran, and the names of its other tools. Tool arguments and results are left out: they
  crowd out what the user said. User messages and answers are clipped to 4000 characters,
  agent replies and questions to 1000, and turns stop at 60000 characters of bundle.
  The bundle also has `earlier_messages`, the user's latest messages up to `built_through`
  from `MemoryStore.list_app_messages`: at most 300, clipped to 500 characters, 40000
  characters in all. They let a build see a request that keeps coming back.
  The curator gets the time of the build (`built_at`), of each message (`created_at`) and of
  each entry's last write (`updated_at`) as UTC dates. It is told to store calendar dates
  for facts that hold for a limited time, never wording like "currently", so memory stays
  true between builds.
- **curate** passes through without calling the model when there are no new
  turns. Otherwise it submits one `cortex-agent` request with a fixed request
  id (run and task), so a replay reattaches to it, and validates its
  structured output (`profile`, `upserts`, `deletes`).
- **write** calls `CortexStore.apply_build` in one transaction: a
  compare-and-set on the version `collect` read, raising
  `CortexConflictError` if a build or an app edit landed in between. Pinned
  `app` entries are never changed or deleted; an upsert naming an unknown
  entry adds a new one. The watermark moves to the last covered turn, and a
  retried write finds its run id in `last_build` and returns the stored
  result.

The result reports `turns_covered`, `entries_written`, `entries_deleted` and
`remaining`. Rerun while `remaining` is above 0. It also has `notify: false`, so a build can
run on a schedule: `POST /api/v1/workflow/cortex-build/schedules` with a `cron` and the
same `app_id` and `policy_id`, one schedule per app.

Each scheduled run covers one batch of turns: up to `limit`, or fewer when the bundle
reaches its size cap. A schedule does not run again sooner when turns remain, and nothing
is reported to a conversation. Before scheduling an app that already has turns, run builds
until `remaining` is 0. Then pick a `cron` and `limit` that cover more turns than the app
adds between runs, and check `remaining` in the runs' results: if it keeps growing, run
builds more often.

`cortex-agent` has no tools, not even the sandbox's, and `max_steps=4`. Its output limit is
32,768 tokens per call, which covers the model's thinking and its answer; the
model it runs on must allow that many. It selects its
provider like masher's agents, with `CORTEX_AGENT_<PROVIDER>_MODEL`
overrides.

### Curator guidance

An app can add its own rules for what builds keep:

```python
HostBuilder().enable_cortex(
    curator_guidance=(
        "Leave out street addresses and account numbers. "
        "Leave out followed feeds: the app stores those itself."
    ),
)
```

The guidance is added after the built-in rules in the curator's prompt, for
every build on the host. It covers the entries and the profile, including
build entries already stored. Pinned `app` entries stay as they are, but the
profile leaves out what the guidance excludes. A build with no new turns does
not run the curator, so new guidance takes effect on the next build that has some.

Guidance is an instruction to a model. It makes storing a detail less likely
and does not guarantee it.

## Cortex API

Mounted under the host's API prefix only when Cortex is enabled, behind the
host's API key.

| Route | Does |
|---|---|
| `GET /cortex/apps/{app_id}` | `profile`, `built_through`, `version`, `entry_count`, `updated_at` |
| `GET /cortex/apps/{app_id}/entries` | Entries newest first; `q`, `origin` (`build`/`app`), `limit` (1-200, default 50), `after` (the previous page's `next`) |
| `POST /cortex/apps/{app_id}/entries` | Create an `app` entry from `topic` and `content`; creates the app row if missing |
| `PATCH /cortex/apps/{app_id}/entries/{entry_id}` | Change `topic` or `content`; the entry becomes `app` |
| `DELETE /cortex/apps/{app_id}/entries/{entry_id}` | Delete one entry |
| `DELETE /cortex/apps/{app_id}` | Delete the app's whole Cortex |

Writes return the app's new `version`. Unknown apps and entries return
`404 CORTEX_NOT_FOUND`, and a malformed `app_id` returns `400 INVALID_APP_ID`.
The profile is written only by builds, so an app shapes it by editing entries
and running a build. A deleted entry is not relearned from turns already
built; deleting the whole Cortex resets the watermark, so the next build
starts from the app's first turn.
