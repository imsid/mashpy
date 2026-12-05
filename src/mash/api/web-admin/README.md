# Admin UI

Reference for the Mash admin dashboard — the React SPA in this directory
(`src/mash/api/web-admin/`). It is built with Vite, bundled into
`src/mash/api/static/admin/`, and served at `/admin` by `mash.api.admin_ui`
(mounted only when the bundle is present).

This README maps every dashboard tab to what it surfaces and the API call that
feeds it, without duplicating component source. For HTTP route internals see
`../README.md`; for the telemetry data model see
`src/mash/runtime`.

## What this answers

- "Is X tracked / visible in the admin UI?" — find the tab below.
- "What does X mean in the UI?" — each tab lists what it displays.
- "Which tab shows X?" / "What endpoint feeds tab Y?" — see the tab table.

## Stack & layout

- React 18 + `react-router-dom`, Vite, Tailwind. Entry: `src/main.jsx` → `App.jsx`.
- `App.jsx` declares the routes; `components/Shell.jsx` renders the left-nav and
  the routed `<Outlet>`.
- Routes (one file per tab) live in `src/routes/`; reusable UI in
  `src/components/`; the API client and helpers in `src/lib/`.
- Layout has two breakpoints: `sm` (single column below it) and `lg` (the
  sidebar is pinned at and above it). Breakpoint logic lives in the shared
  components, not in route files.
- All data is read through `src/lib/api.js`, a thin client over the host API at
  `/api/v1`. Auth rides the same-origin `mash_api_key` cookie. When the API answers
  `401`, `components/AuthGate.jsx` shows a sign-in screen that posts the key to
  `POST /admin/session`, which checks it and sets the cookie — requests carry no explicit Authorization header. The
  success envelope `{ "data": ... }` is unwrapped to `data`; failures raise a
  typed `ApiError`.

## Tabs

Nav order is defined in `components/Shell.jsx`. The sidebar is grouped into
**Deployment** (Host, Agents, Workflows, Tools, Skills: what the host is made
of) and **Activity** (Runs, Schedules, Logs, Thoughts, Feedback, Evals — what the deployment
did), with Overview on top and Reference below a divider. Each tab is a route
component in `src/routes/`.

| Tab | Route | Surfaces | API (`api.*` in `lib/api.js`) → endpoint |
| --- | --- | --- | --- |
| Overview | `/` (`Overview.jsx`) | Per-agent usage/cost and recent-session rollups across the host; summary cards and charts. | `listAgents` → `GET /agent`; per agent `usage` → `GET /telemetry/usage`, `listSessions` → `GET /agent/{id}/sessions` |
| Host | `/host` (`Host.jsx`) | The host's id and the agents and workflows the companion routes to; post a test message as an event in a session, with an app and a policy, which the companion routes. | `getHost` → `GET /host`; `postEvent` → `POST /sessions/{id}/events` |
| Agents | `/agents` (`Agents.jsx`) | Every agent on the host, what routes to it or uses it, with View logs and View thoughts shortcuts. | `listAgents` → `GET /agent`, `getHost` → `GET /host` |
| Workflows | `/workflows` (`Workflows.jsx`), `/workflows/:workflowId` (`WorkflowDetail.jsx`), `/workflows/:workflowId/runs` (`WorkflowRuns.jsx`), `/workflows/:workflowId/runs/:runId` (`WorkflowRunDetail.jsx`) | Registered workflow definitions, typed step pipelines, schema-driven run submission, store-backed run history, live step status, snapshots, audit events, results, and resume/run-again actions. | `listWorkflows` → `GET /workflow`; `getWorkflow` → `GET /workflow/{id}`; `runWorkflow` → `POST /workflow/{id}/run`; run/history/audit methods under `/workflow/{id}/runs` |
| Schedules | `/schedules` (`Schedules.jsx`), `/schedules/:scheduleId` (`ScheduleDetail.jsx`) | Workflow schedules filtered by status: cron (UTC), next run, end time, run count and failures in a row; one schedule's input, last output and newest runs, with pause, resume and cancel. Schedule times print in UTC. | `listWorkflowSchedules` → `GET /workflow-schedules`; `getWorkflowSchedule` → `GET /workflow-schedules/{id}`; `changeWorkflowSchedule` → `POST /workflow-schedules/{id}/{pause,resume,cancel}` |
| Tools | `/tools` (`Tools.jsx`), `/tools/:toolName` (`ToolDetail.jsx`) | Tool catalog as cards with invocation counts; detail view per tool. | `listTools` → `GET /tools`; `listToolInvocations` → `GET /telemetry/tool-invocations` |
| Skills | `/skills` (`Skills.jsx`), `/skills/:skillName` (`SkillDetail.jsx`) | Skill catalog as cards with invocation counts; detail view per skill. | `listSkills` → `GET /skills`; `listSkillInvocations` → `GET /telemetry/skill-invocations` |
| Logs | `/logs` (`Logs.jsx`) | Session rollups with their traces (tokens plus cache read/write at both levels), filterable by participating agent and by workflow, with a session count; plus CLI command activity. | `listSessionRollups` → `GET /telemetry/sessions` (`agent_id`, `workflow_id`, returns `total`); `listTraces` → `GET /telemetry/traces` |
| Thoughts | `/thoughts` (`Thoughts.jsx`) | Latest 50 traces with nonempty original summaries, Agent filter, underlined phrases, Mushy expressions, and direct trace-log links. | `listThoughts` → `GET /telemetry/thoughts`; `thoughtExpressionUrl` → authenticated `/telemetry/thoughts/expressions/{asset}` |
| Feedback | `/feedback` (`Feedback.jsx`) | Submitted feedback, filterable by agent and free-text query. | `listFeedback` → `GET /feedback`; `listAgents` → `GET /agent` |
| Evals | `/evals` (`Evals.jsx`), `/evals/:evalId` (`EvalDetail.jsx`), `/evals/:evalId/experiments/:experimentId` (`ExperimentDetail.jsx`), `/evals/:evalId/compare` (`ExperimentCompare.jsx`) | Synthetic eval datasets and rubrics; experiments with per-run scores, detail and side-by-side compare views. | `listEvals` → `GET /evals`; `getEval` → `GET /evals/{id}`; `listExperiments` → `GET /evals/{id}/experiments`; run/compare views under the same prefix |
| Reference | `/reference` (`Reference.jsx`) | Generated API reference from the live OpenAPI schema, plus the bundled CLI reference (`src/cli.json`). | `openapi` → `GET /api/v1/openapi.json` |

Notes:

- The **Tools** and **Skills** tabs (catalog cards + detail views) were added in
  the admin-ui change that introduced `ToolDetail.jsx` / `SkillDetail.jsx`.
- Tool/skill invocation **counts** come from telemetry
  (`/telemetry/tool-invocations`, `/telemetry/skill-invocations`), while the
  catalog of available tools/skills comes from the host (`/tools`, `/skills`).

## Shared components (`src/components/`)

- `Shell.jsx` — left-nav + routed outlet (the tab list lives here). The nav is
  pinned at `lg` and behind a hamburger drawer below it.
- `Page.jsx` — `PageHeader`/page scaffold used by every route.
- `Table.jsx`, `BarChart.jsx`, `Chip.jsx`, `Json.jsx`, `Markdown.jsx`,
  `CopyId.jsx` — presentation primitives. `Table` renders its rows as stacked
  cards below `sm`, driven by the same `columns` config plus two optional
  fields, `primary` (a card title line) and `hideOnMobile`. `BarChart`
  measures its container and drops trailing buckets rather than drawing bars
  below 6px, so a caller that labels its own window (Overview's "Last N days")
  should narrow the series it passes.
- `Filters.jsx` — `FilterBar` / `FilterField` / `FilterActions`, the filter row
  above a list. Fields stack below `sm`; `FilterField`'s `width` is the
  desktop width only.
- `StatGrid.jsx` — `StatGrid` plus the `Stat` and `StatTile` variants, for a
  row of headline numbers.
- `Tabs.jsx` — the scrollable tab strip used by Logs, Reference, EvalDetail,
  and the run-workflow drawer.
- `Drawer.jsx` / `TraceDrawer.jsx` — slide-over panels; `TraceDrawer` renders a
  session trace. `Drawer` is a full-screen sheet below `sm`.
- `Form.jsx`, `State.jsx` — form controls and load/empty/error state wrappers
  (`State` pairs with `lib/useApi.js`).
- `components/workflows/` — workflow pipeline, status, run submission, and step
  inspection components.

## Helpers (`src/lib/`)

- `api.js` — the API client (`api.*` methods above) and `ApiError`.
- `useMediaQuery.js` — `useMediaQuery`, `useBreakpoint`, and `useScrollLock`,
  plus the `BREAKPOINTS` map the layout is built on.
- `useApi.js` — `useApi(loader, deps)` hook returning `{ data, error, loading }`.
- `format.js` — duration/number/token formatting.
- `conversation.js` — shaping session history into a renderable conversation.
- `workflow.js` — schema projection, input validation, catalog classification,
  queued-step merging, and workflow event helpers.

## Build & serve

- Dev: `npm install` then `npm run dev` (Vite) in this directory.
- Build: `npm run build` emits into `dist/`; use `make admin-web-package-sync`
  from the repo root to build and copy into `../static/admin/`. `mount_admin_ui` then
  exposes `/admin`, `/admin/{path}`, and `/admin/assets/...`. When the bundle is
  absent the route is simply not mounted.

## Thoughts

The feed reads existing `chat.end` events; opening it never
calls a model. `components/thoughts/ThoughtTrace.jsx` renders original Markdown
with `lib/thoughts.js` applying exact-substring accents only to prose (not code
or links). The local phrase rules are presentation heuristics, not rewritten
summaries. Reduced-motion users receive PNG counterparts of the bundled GIFs.
All 50 qualifying traces appear in normal document flow; there is no individual
summary picker, playback, public sharing, or automatic older-page loading.
