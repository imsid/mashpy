# API

Lightweight reference for the HTTP surface composed by `src/mash/api/app.py`
and implemented in `src/mash/api/routes/`.

This README lists the exposed routes, the common request/response conventions, and the main query/body fields without duplicating full OpenAPI schemas.

## Base Surface
- Default bind: `http://127.0.0.1:8000`
- API prefix: `/api/v1`
- OpenAPI JSON: `/api/v1/openapi.json`
- Swagger UI: `/api/v1/docs`
- Root discovery: `/`
- Admin dashboard SPA: `/admin`, `/admin/`, `/admin/{path:path}` (mounted only when its bundle is built into `static/admin`). Its pages carry a `Content-Security-Policy` that allows only its own scripts and Google Fonts, `X-Frame-Options: DENY` and `X-Content-Type-Options: nosniff`.
- Admin static assets: `/admin/assets/...`
- Admin sign-in: `POST /admin/session` (mounted with the SPA)

## Auth
- If `MashHostConfig.api_key` is unset, API routes are open, so `run_host` and `mash host serve` refuse to bind anything but a loopback address (`127.0.0.1`, `::1`, `localhost`) without one.
- If `api_key` is set, every `/api/v1/*` route requires one of, compared in constant time:
  - `Authorization: Bearer <token>`
  - `X-API-Key: <token>`
  - `mash_api_key` cookie
- The OpenAPI schema and Swagger UI sit under `/api/v1`, so they need the key too.
- A request body under `/api/v1`, or to `POST /admin/session`, may be at most 4 MiB (`MAX_API_BODY_BYTES` in `middleware.py`). FastAPI reads a body before it checks the key, so `BodyLimitMiddleware` answers a larger one with `413 BODY_TOO_LARGE` first: at once when `Content-Length` says so, otherwise once the body passes the cap.
- Serving `/admin` sets no cookie. The SPA asks for the key when the API answers `401` and posts it to `POST /admin/session` as `{"api_key": "..."}`. A wrong key is `401 UNAUTHORIZED`; the right one sets the `mash_api_key` cookie (`HttpOnly`, `SameSite=Strict`, `Path=/api/v1`, and `Secure` over HTTPS). With no key configured it answers `200` and sets nothing.
- `/h2a/*` and `/sandbox/*` are the relays agent processes use for the companion's routed requests, the workflow manager's runs and schedules, and the sandbox tools. They do not use the API key: each call carries the caller's agent token, derived from `MASH_HOST_SECRET` and the agent id. Without a host secret they return `503 H2A_UNAVAILABLE` and `503 SANDBOX_UNAVAILABLE`.
- `/s/<link token>/*` are links into a policy's sandbox (see Sandbox Links). They do not use the API key: the link token names the policy and only the host can make one.
- `/browser/*` is the relay agent processes use for the browser tools, with the agent token like `/sandbox/*`. `/s/<view token>/browser/*` are live views of a policy's browser during a sign-in (see Browser Live Views); the view token names the policy and the request, and lapses when the interaction closes or the token expires; a view connected then is closed.

## H2A Relay

Raw H2A (no `{data}` envelope), so an agent process calls it with a plain `AgentClient` at `{host}/h2a`.

The companion's process starts the request it routes a message to here. The workflow manager starts, schedules, reads and changes its conversation's workflow runs and schedules here; every workflow route below refuses any other caller with `403 FORBIDDEN`.

`POST /h2a/agent/{agent_id}/request`
- Body: an H2A request (section 6.1 of the RFC) with `parent.kind` `conversation` and the request's `host` snapshot. The companion sends one for each agent route.
- `agent_id` must be one of the `agents` in the host snapshot stored with the parent request; a parent without a host has no targets.
- A `conversation` request comes only from the companion, and its `session_id` must be the parent request's session: the conversation whose board it reads.
- `401 UNAUTHORIZED` for a token that matches no agent; `403 FORBIDDEN` when the caller is not the companion or not `parent.agent_id`, `agent_id` is not in the host, or the session is not the parent's.
- The routed request gets the parent request's `app_id`, `policy_id` and policy snapshot; a body that names other values gets `403 FORBIDDEN`.
- Forwards to the agent's client and returns `202` with the accepted payload.

`POST /h2a/workflow/{workflow_id}/run`
- Body: `{parent: {request_id}, input, dedup_key?, max_attempts?}`. Sent by the workflow manager's `manage_workflow` run; its dedup key is the request id and a digest of the model step and the call.
- The parent request must belong to the caller, and the workflow must be one of the host's members. The run acts for the parent request's app and policy and reports to its session: its exit event goes there. `dedup_key` must begin with the parent request id; a key that names an active run returns that run with `200` instead of starting another.
- Returns `{run_id, workflow_id, status, schedule_id, created_at, result, error}` with `202`. An input the workflow's `input_model` refuses is `422 INVALID_INPUT` with the validation errors in `error.details`; a definition the host refuses is `400`.

`POST /h2a/workflow/{workflow_id}/schedule`
- Body: `{parent: {request_id}, input, cron, until?, run_now?, dedup_key?, max_attempts?}`: a member workflow to run at the times of `cron` (UTC). The schedule acts for the parent request's app and policy and reports to its session. Returns and errors as `POST /h2a/workflow-schedules`.

`POST /h2a/workflow-runs`
- Body: `{parent: {request_id}, definition, input, dedup_key?, max_attempts?}`: a workflow the workflow manager composed. The definition runs without being registered; the host checks it as it checks a registered one (`400 INVALID_DEFINITION`). Otherwise as above.

`POST /h2a/workflow-schedules`
- Body: `{parent: {request_id}, definition, input, cron, until?, run_now?, dedup_key?, max_attempts?}`: a composed workflow to run at the times of `cron` (UTC). The schedule acts for the parent request's app and policy and reports to its session. A definition or cron the host refuses is `400 INVALID_DEFINITION`; a key that names an open schedule returns it with `200`.
- Returns `{schedule_id, workflow_id, cron, until, status, end_reason, next_fire_at, fires, failures, last_run_id, last_output, created_at}` with `202`.

`GET /h2a/runs?parent_request_id=`
- The runs the parent request's session started, for its app and policy, newest first, as `{runs: [...]}`. `manage_workflow` `list` reads it.

`POST /h2a/runs/{run_id}/cancel`
- Body: `{parent: {request_id}}`. Cancels one of the parent request's session's runs; `404 RUN_NOT_FOUND` for any other run.

`GET /h2a/schedules?parent_request_id=`
- The schedules the parent request's session set up, for its app and policy, newest first, as `{schedules: [...]}`, each with its `workflow_input` and `max_attempts`. `manage_workflow` `list` reads it.

`POST /h2a/schedules/{schedule_id}/{edit|pause|resume|cancel}`
- Body: `{parent: {request_id}}`, and for `edit` any of `cron`, `until` (`null` removes the end), `input` and `max_attempts`, as `PATCH /api/v1/workflow-schedules/{schedule_id}`. Changes one of the parent request's session's schedules; `404 SCHEDULE_NOT_FOUND` for any other, `409 SCHEDULE_ENDED` to change one that ended, `400 INVALID_REQUEST` for a cron out of bounds or an unknown field, `422 INVALID_INPUT` for a refused input. `manage_workflow` `pause`, `resume`, `edit` and `cancel` call it.

## Sandbox Relay

Every relay call names the request it serves. The host reads the request's identity: an unknown request returns `404 REQUEST_NOT_FOUND`, another agent's request `403 FORBIDDEN`. It acts in the sandbox of the request's policy, in the caller's folder, starting the sandbox if needed. A request whose policy says `"sandbox": false` gets `403 FORBIDDEN`. `503 SANDBOX_UNAVAILABLE` when the host has no sandboxes or one fails to start; `503 SANDBOX_CAPACITY` when `MASH_SANDBOX_MAX_RUNNING` sandboxes are all busy. No `{data}` envelope.

`POST /sandbox/exec`
- Body: `{request_id, command, timeout, stdin?}`; `timeout` defaults to 30 seconds and may be at most 1800. Sent by `run_code` with the agent's token.
- Runs the command with `stdin` as its input and returns `{output, exit_code, timed_out}`. The command sees `MASH_FILES_URL` (the link to the caller's folder) and `MASH_PORTS_URL`.

`PUT /sandbox/files?request_id=&path=` and `GET /sandbox/files?request_id=&path=`
- Write the body to, or read, one file at `path` in the caller's folder; sent by `edit_file`, `sandbox_put` and `sandbox_get`. `path` must stay in the folder (`400` otherwise); a missing file is `404 FILE_NOT_FOUND`; files are limited to 100 MB (`413`).

## Sandbox Links

Links open in a browser with no API key. `<link token>` is `<base64url(policy_id)>.<hmac>`, derived from `MASH_HOST_SECRET`; a token the host did not make is `404`. A link starts a stopped sandbox. Responses carry `Content-Security-Policy: sandbox allow-scripts ...`, so a page the model wrote runs scripts but cannot use the host's origin.

`GET /s/<link token>/files/<agent_id>/<path>`
- Serves the file from that agent's folder of the policy's sandbox, with a content type from its extension. A path ending in `/` serves its `index.html`.

`/s/<link token>/ports/<n>/<path>` (any method)
- Forwards HTTP to a server listening on port `n` in the policy's sandbox, through the sandbox daemon. `/s/<link token>/ports/<n>` redirects to the trailing slash, so pages can use relative URLs. `502 PORT_UNREACHABLE` when nothing listens. Request and response bodies stream through without being held in memory; WebSockets are not forwarded. A `Location` header is passed on only when it is relative, so the server cannot redirect a user to another site from the host's origin.

Commands get the bases as `MASH_FILES_URL` and `MASH_PORTS_URL`, under `MASH_PUBLIC_URL` (default: the bind address).

## Browser Relay

Every call names the request it serves, and the host checks it as the sandbox relay does: `404 REQUEST_NOT_FOUND` for an unknown request, `403 FORBIDDEN` for another agent's request or an agent whose spec lists no `browser_sites()`. It acts in the browser of the request's policy, on the caller's sites intersected with the policy's `browser_sites`, starting the browser if needed. An empty intersection is `403 FORBIDDEN`. `503 BROWSER_UNAVAILABLE` when the host has no browsers or one fails to start; `503 BROWSER_CAPACITY` when `MASH_BROWSER_MAX_RUNNING` browsers are all busy. No `{data}` envelope. Results are `{content, images, page_url, is_error}`, where `images` are `{media_type, data}` with base64 data.

`POST /browser/call`
- Body: `{request_id, tool, arguments}`. `tool` is one of the relayed Playwright MCP tools (`mash.browser.catalog.RELAYED_TOOLS`); another name is `400 UNKNOWN_TOOL`.
- Runs it in the request's own tab. A URL outside the caller's sites, or a page a call lands on outside them, comes back as an error result and the page is not shown.

`POST /browser/save`
- Body: `{request_id, download_id, path}`. Copies a finished download into `path` in the caller's sandbox folder; sent by `browser_save`.

`POST /browser/upload`
- Body: `{request_id, path, target, element?}`. Reads `path` from the caller's sandbox folder, clicks `target` to open the file chooser, and picks the file; sent by `browser_upload`.

`POST /browser/handoff` and `POST /browser/handoff/end`
- Body: `{request_id}`. Start brings the request's tab to the front and returns `{}`; links are minted later on the event (`POST /api/v1/sessions/{session_id}/events/{event_id}/interactions/{interaction_id}/handoff`). End revokes every link minted for the request and returns the page. The runtime sends both around a `browser` interaction.

## Browser Live Views

`<view token>` is `<base64url(claims)>.<hmac>` over the policy, the request, an expiry (`MASH_BROWSER_HANDOFF_SECONDS` after it is minted, default 900) and a nonce, derived from `MASH_HOST_SECRET`. A request's token works until it expires or the interaction closes; one made by `mash browser view`, for no request, works until it expires. Otherwise `404`.

`GET /s/<view token>/browser/`
- Redirects to noVNC's client, `vnc.html`, set to connect to the websocket below.

`GET /s/<view token>/browser/<path>`
- Serves noVNC's client files from the policy's browser.

`WS /s/<view token>/browser/websockify`
- Bridges noVNC to the VNC server on the display Chromium draws to. No `frame-ancestors` restriction, so an app can embed the view. The host closes the socket when the interaction closes or its token expires.

## Response Shape
- Success responses use the envelope: `{"data": ...}`
- Error responses use the envelope:

```json
{
  "error": {
    "code": "ERROR_CODE",
    "message": "human readable message",
    "details": {}
  }
}
```

- Validation errors return `422` with `code = "VALIDATION_ERROR"`.
- Runtime client failures return `502` with `code = "RUNTIME_CLIENT_ERROR"`.

## Bodies
- A new event (see Sessions And Events)

```json
{
  "event_id": "required: 1 to 255 letters, digits, . _ : -",
  "app_id": "required: 1 to 255 letters, digits, . _ : @ -",
  "policy_id": "required: an existing policy",
  "message": "required non-empty string",
  "context": "optional prompt text",
  "metadata": "optional JSON object, never shown to the model",
  "structured_output": "optional JSON-schema object",
  "agent_id": "optional: one of the host's agents, to route to with no model call"
}
```

- An answer to an interaction of an existing event

```json
{
  "event_id": "required: the event",
  "interaction_id": "required",
  "response": "required: fits the interaction's schema"
}
```

- A policy

```json
{
  "sandbox": true,
  "browser_sites": null,
  "wait_max_seconds": 86400
}
```

- `CompactSessionRequest`

```json
{
  "reason": "manual"
}
```

## Endpoints

### Discovery And Meta

`GET /`
- Returns service-level discovery info:
  - `service`
  - `api.version`
  - `api.base`
  - `api.openapi`
  - `api.docs`

`GET /api/v1/health`
- Health and deployment summary.
- Returns:
  - `status`, `service`, `api_version`
  - `deployment.host`: the host's id and the agent and workflow ids the companion routes to
  - `deployment.agents`
  - `observability.enabled`
  - `observability.memory.search_available`
  - `observability.memory.default_limit`

`GET /api/v1/agent`
- Lists the host's agents, each with its `status` (`running`, `starting`, `unavailable`).
- Returns `agents`.

### Host

`GET /api/v1/host`
- Returns `host_id` (internal, new on every build), `agents` (the member
  agents the companion routes to, each with its metadata) and `workflows`
  (the member workflow ids). The deploy defines them; no route changes them.

`GET /api/v1/host/snapshot`
- Returns `host_composition` (`host_id`, `agents`, `workflows`) and
  `agent_spec_snapshot`, per-agent spec state for the companion and each
  member: what an eval experiment records when it starts.

`GET /api/v1/tools`, `GET /api/v1/skills`
- Each tool or skill the host's agents have, with the agents that have it.

`GET /api/v1/agent/{agent_id}`
- Returns `{"agent": ...}`: the agent's metadata and `status`. It does not call the agent.
- Path params:
  - `agent_id`
- Returns:
  - `agent`
  - `session`

### Policies

`PUT /api/v1/policies/{policy_id}`
- Creates the policy, or replaces the whole of an existing one. Body: a policy
  (`sandbox`, `browser_sites`, `wait_max_seconds`); unknown fields fail with
  `422`.
  - `sandbox` (default `true`): `false` drops the sandbox tools, `browser_save`
    and `browser_upload` for requests under the policy, and the `/sandbox`
    relay refuses them.
  - `browser_sites` (default `null`): `null` keeps each agent's own sites; a
    list is intersected with them; `[]` means no browser tools.
  - `wait_max_seconds` (default 86400, at least 60, `null` for no cap): caps
    every interaction's deadline.
- `policy_id`: 1 to 255 letters, digits, `.`, `_`, `:`, `@` or `-`, else
  `400 INVALID_REQUEST`.
- Returns the policy with `policy_id`, `created_at` and `updated_at`.

`GET /api/v1/policies/{policy_id}`
- Returns the policy; `404 POLICY_NOT_FOUND` for an unknown one.

`DELETE /api/v1/policies/{policy_id}`
- Removes the policy's sandbox container and volume and its browser container
  and profile, then the policy. Returns `{deleted: policy_id}`.
- `409 POLICY_IN_USE` while a session on the policy has a queued or running
  event. Sessions and their ledgers stay; a later event naming the policy gets
  `404 POLICY_NOT_FOUND`.

### Sandboxes

For operators, behind the API key, through the host's `SandboxManager`, so
they work with any sandbox provider. `503 SANDBOX_UNAVAILABLE` when the host
has no sandboxes or the provider fails.

`GET /api/v1/sandboxes`
- This deployment's sandboxes, running or stopped, by policy:
  `[{policy_id, name, running, status, started_at, in_flight, idle_seconds}]`.
  `started_at` is Unix seconds when the provider knows it; `in_flight` counts
  calls into the sandbox now; `idle_seconds` is the time since its last use,
  `null` for a sandbox this host is not running.

`POST /api/v1/sandboxes/{policy_id}/stop`
- Stops the sandbox; its files are kept and its next use starts it again.
  Returns `{policy_id, stopped: true}`. `409 SANDBOX_BUSY` while a call is in
  flight.

`/api/v1/sandboxes/{policy_id}/shell` (websocket)
- Only on a host with `MASH_SANDBOX_SHELL=1` (`MashHostConfig.sandbox_shell`):
  anyone with the API key can open a shell in any policy's sandbox. The key
  goes in `Authorization` like the HTTP routes; a wrong one is refused before
  the socket opens. Query: `agent=<id>` or `root=1`, and `term`, `cols`,
  `rows`. Starts a stopped sandbox, which counts as in use while the shell is
  open, and relays the daemon's `/shell`: binary frames are the terminal's
  bytes, a text frame `{"resize": [cols, rows]}` resizes it. Closes with the
  daemon's code and reason (`1000` `exit <status>`, `4404` for an agent that has
  not used the sandbox), or `4404` for an unknown policy, `4403` for a policy
  with `"sandbox": false`, `1011` when the sandbox cannot be reached.

### Sessions And Events

Every input to a host is an event in a session. Events in a session run one
at a time, in `seq` order. Each starts as one request on the host's
companion, with the policy snapshotted onto it.
The companion either answers the message itself or starts one agent's
request in the same session (the workflow manager for workflow work); the
event then follows that routed request. An event's status is `queued`, `running`,
`waiting` (the companion's request or the routed one has an open
interaction), `completed`, `failed` or `cancelled`. When the last request
ends, its `response` or `error` is copied onto the event, which keeps them
after retention deletes the requests. `request_id` stays the companion's.

`POST /api/v1/sessions/{session_id}/events`
- A new event: body as in Bodies. The first event creates the session and
  binds it to its `policy_id`. The session records the host's id; later
  events are not checked against it.
- Returns `202 {session_id, event_id, request_id, seq, status, interactions,
  response, error, ...timestamps}`. `request_id` is derived from the session
  and event ids, so it is known while the event is queued.
- An `event_id` the session already has returns `200` with that event and
  changes nothing, whatever the body.
- `404 POLICY_NOT_FOUND`; `409 SESSION_POLICY_MISMATCH` when the session is
  bound to another policy; `400 INVALID_STRUCTURED_OUTPUT` for a schema that fails
  validation; `400 INVALID_REQUEST` for a missing field or an unknown one, or
  a `source` other than `user` (only the host posts `workflow` events);
  `400 INVALID_APP_ID` or `INVALID_POLICY_ID` for a malformed id;
  `400 UNKNOWN_AGENT` for an `agent_id` that is not one of the host's agents.
  No event is stored on an error.
- Reads a W3C `traceparent` header (and `tracestate`). A valid one is stored
  on the request's `invoke_agent.start`, and the request's spans export inside
  the caller's trace; an invalid one is dropped.
- `context` is a freeform string the companion passes to the routed request,
  appended to that agent's system prompt for this request only. Use it for per-event
  facts like the thread's channel and author, workspace state, or the current
  date.
- `metadata` is an opaque JSON object for code, not the model. It is stored
  on the request (a crash-replayed request reruns with the same metadata),
  bound for the duration of the run so tools can read it via
  `mash.logging.get_request_metadata()`, and passed to the routed request.
  The event reports the `metadata` it was posted with, or `null`.
- Tools in the routed request read the event's session with
  `mash.logging.get_event_session_id()`. The H2A relay sets it from the
  companion's request as stored, never from the caller's body. In a request a
  workflow run made, it is the run's `origin_session_id`, or `None`.
- `structured_output` goes to the routed request, whose response carries it.
- `agent_id` names the agent this one message goes to. The companion routes
  it there with no model call and no board read, `picked_by` `caller`; the
  next message goes through the companion's call as usual. The event reports the `agent_id` it
  was posted with, or `null`.
- Every event has a `source`: `user` for one posted here, `workflow` for a
  workflow run's exit event, which the host posts to the run's origin session
  with id `run:<run_id>:exit`. The companion routes it to the workflow manager
  with no model call. It is reported with the event and kept on the manager's
  board entry, labelled `workflow exit`.

`POST /api/v1/sessions/{session_id}/events` with `interaction_id`
- An answer: `{event_id, interaction_id, response}` and nothing else, else
  `400 INVALID_REQUEST`. It goes to whichever of the event's requests asked,
  the companion's or the routed one, and stores no event.
- Interactions arrive on the stream as `request.interaction.create` with
  `interaction_id`, `type`, `prompt`, `schema` and `timeout_seconds`:
  - `info`: `response` is text. The companion asks one for each required
    workflow input it could not fill.
  - `choice`: a list of the options picked. The companion asks one, over the
    host's agent ids, when it cannot tell which agent a message is for.
  - `approval`: `approve`, `deny` or `skip`, for an approval-gated tool.
  - `browser`: a sign-in handoff from `browser_handoff`. Get a link from the
    handoff route below, show it to the user (a button that opens it, or the
    view in an iframe), then answer `done` when they finish or `cancel`.
- `request.interaction.ack` follows with the `response`, plus `timed_out` or
  `cancelled` when set.
- Returns `200 {event_id, request_id, status, interaction_id}`.
- `404 EVENT_NOT_FOUND`; `404 INTERACTION_NOT_FOUND` when the request has no
  such interaction (a queued event has none); `400
  INVALID_INTERACTION_RESPONSE` for a response the schema does not allow;
  `409 INTERACTION_CLOSED` once another answer, a timeout or a cancel closed
  it. Repeating the stored answer returns `200`.

`GET /api/v1/sessions/{session_id}/events/{event_id}`
- The event's state: `request_id`, `seq`, `status`, the `message` it posted, the open `interactions`
  of the companion's and the routed request, `response`, `error`, and the timestamps. `404
  EVENT_NOT_FOUND`.

`GET /api/v1/sessions/{session_id}/events/{event_id}/stream`
- Server-Sent Events: the companion request's frames, then the routed
  request's, each with `id: <seq>`, `event: <name>` and `data: <json>`. The
  companion's `request.completed` is left out when it routed the message, and
  each request's ids are numbered on from the last one's, so one `after`
  covers them all.
- When the companion has several agents work on the message, the frames of each
  follow in turn. An agent's end whose result goes back to the companion is
  `agent.completed` or `agent.error`, with the data `request.completed` or
  `request.error` would carry. It doesn't end the stream.
- Query params: `after` (default `0`), the `id` of the last frame the reader
  has. A reader that lost its connection passes it and misses or repeats
  nothing.
- While the event is queued the stream holds with an `event.queued` frame and
  `: keepalive` comments, then relays the request from its first frame. An
  event cancelled while queued gets one `event.cancelled` frame. An event
  whose request retention deleted gets one end frame built from the event.
- Streamed token output arrives as `event: agent.trace` frames whose
  `data.event_type` is `chat.delta`, with the text chunk at
  `data.payload.payload.text`. Concatenate them in arrival order to render the
  answer live. The final response is on `request.completed`.
- Ends with `request.completed`, `request.error`, `request.cancelled` or
  `event.cancelled`.

`GET /api/v1/sessions/{session_id}/events`
`GET /api/v1/events`
- The session's events, or every session's, in `seq` order, each
  in the shape above.
- Query params: `status` (comma-separated reported statuses, else
  `400 INVALID_REQUEST`), `after_seq` (default `0`), `limit` (default 100, at
  most 500). An app that restarted finds what it was following with
  `status=running,waiting`.

`GET /api/v1/events/stream`
- Server-Sent Events: new events, in `seq` order, as
  `event: event.posted` with `id: <seq>` and the event in the shape above, as
  it was when read. An app sees the events it didn't post this way, such as a
  workflow run's exit event. A quiet stream gets `: keepalive` comments.
- Query params: `after_seq` (default `0`), the `seq` of the last event the
  reader has; `session_id`, to follow one session's events only (every
  session's without it).

`GET /api/v1/sessions/{session_id}/board`
- The conversation's board in numbers, from the latest summary on:
  `threshold` (the companion's `compaction_token_threshold`, 0 when
  compaction is off), `board_tokens`, `headroom` (`threshold - board_tokens`;
  null when compaction is off, below 0 when a turn took the board past the
  threshold and its summary is not written yet), `last_seq`,
  `entries_since_summary`, `last_summary` (`seq`, `created_at`, `covers`,
  `reason`, `tokens`; null before the first summary) and `by_author`.
- `by_author` has one row per author with `author`, `kind` (`agent` or
  `summary`), `entries`, `tokens`, `share` of `board_tokens` and `largest`.
  The rows add up to `board_tokens`.
- Sizes are the board's estimate, about 4 characters per token, the same
  number compaction checks.
- `503 BOARD_UNAVAILABLE` without the host's shared memory store.

`GET /api/v1/sessions/{session_id}/board/entries`
- The conversation's entries with `after < seq < before`, in `seq` order,
  each with `seq`, `trace_id`, `agent_id`, `author`, `kind` (`turn`,
  `failed`, `cancelled` or `summary`), `created_at`, `tokens`
  (what it added), `board_tokens` (the board's size after it),
  `user_message` and `agent_response`; a summary adds `covers` and `reason`,
  a failed entry its `error`.
- Query params: `after`, `before`, `limit` (default 100, at most 500). With
  only `before`, the last `limit` before it.
- Returns `entries`.

`POST /api/v1/sessions/{session_id}/events/{event_id}/cancel`
- A queued event becomes `cancelled`. A running one has the companion's
  request cancelled, or the routed request once there is one, and its open
  interactions acked as cancelled. The message stays on the board as a
  `cancelled` entry. The event closes when the request it follows ends.
- Returns the event. `409 EVENT_TERMINAL` once it has ended.

`POST /api/v1/sessions/{session_id}/events/{event_id}/interactions/{interaction_id}/handoff`
- For an open `browser` interaction of the routed request, mints a live-view
  link to that request's tab and returns `{url, expires_at}`. Each call mints
  a new link, valid `MASH_BROWSER_HANDOFF_SECONDS` (default 900); earlier ones
  keep working until they expire or the interaction closes.
- `404 INTERACTION_NOT_FOUND` for an interaction that is not an open browser
  one; `503 BROWSER_UNAVAILABLE` when the host has no browsers.

### Runtime Requests

Requests start only from a session's queue. These routes read them.

`GET /api/v1/agent/{agent_id}/request/{request_id}/events`
- Server-Sent Events stream for one request, the same frames as an event's
  stream. Use it for one request on its own, such as the routed request.
- Query params:
  - `after` (optional, default `0`): the `id` of the last frame the reader
    has.
- Terminates when event name is `request.completed`, `request.error`, or
  `request.cancelled`.

`GET /api/v1/agent/{agent_id}/request/{request_id}/status`
- Returns the request's recorded status.
- Path params:
  - `agent_id`
  - `request_id`
- Returns:
  - `request_id`
  - `status`: `running` | `completed` | `failed` | `cancelled`
- Use this to check request state when the SSE stream goes silent (e.g., after a
  process crash). A `running` request continues when its agent's process
  restarts.

### Sessions

`GET /api/v1/agent/{agent_id}/sessions`
- Lists the agent's most recently active sessions, newest first, each with
  `session_id`, `turn_count`, `last_activity_at`, `context_tokens` (the latest
  turn's context size) and
  `first_message` (the first 200 characters of the session's first user
  message).
- For `companion`, the sessions are the host's conversations: rows of the
  `sessions` table, counted over every agent's entries, with `context_tokens`
  set to the board's size (the last entry's `board_tokens`).
- Path params:
  - `agent_id`
- Query params:
  - `limit` (default 50, at most 500)
  - `app_id` optional: only the sessions with that app's turns
- Returns `sessions` and `limit`.

`POST /api/v1/agent/{agent_id}/sessions/lookup`
- Lists only the sessions the caller names, as the `GET` above lists them:
  newest first, with the same fields. An app that keeps its own record of
  whose sessions are whose names that user's sessions here. Unknown ids are
  left out.
- Body: `session_ids` (at most 1000), and optional `app_id` and `limit` as
  in the `GET`. The ids go in the body because an app may name hundreds.
- `400 INVALID_REQUEST` for a malformed session id.
- Returns `sessions` and `limit`.

`GET /api/v1/agent/{agent_id}/sessions/{session_id}`
- Returns session info for a specific session id.
- Path params:
  - `agent_id`
  - `session_id`
- Returns `agent_id`, `session_id`, `model`, `max_steps`,
  `context_tokens` (the latest turn's context: the input and output tokens of
  its last model call; for `companion`, the board's size, which it compacts
  at its `compaction_token_threshold`), and
  what the session's requests spent, the requests they routed included: `total_tokens` (input plus output),
  `cache_read_tokens`, `cache_write_tokens`, and `usage`:
  `{ request_count, routed_count, input_tokens, output_tokens, total_tokens,
  cache_read_tokens, cache_write_tokens, agents }`. `agents` has a row per
  agent, `{ agent_id, models, request_count, routed_count, input_tokens,
  output_tokens, cache_read_tokens, cache_write_tokens }`; agents the
  session's own requests ran come first, then the agents they routed to, by
  tokens.

`GET /api/v1/agent/{agent_id}/sessions/{session_id}/requests`
- Lists the session's requests from every agent in it, newest first, read from
  `runtime_request` on the host.
- Query params: `status` (`running` | `completed` | `failed` |
  `cancelled`), `started_by` (`user` or an agent id).
- Returns `requests`, each with `request_id`, `agent_id`, `app_id`,
  `policy_id`, `message`, `status`, `started_by`, `parent_request_id` and
  `started_at`.

`GET /api/v1/agent/{agent_id}/sessions/{session_id}/history`
- Returns the agent's own turns in the session. A conversation's entries,
  whichever agent wrote them, come from
  `GET /api/v1/sessions/{session_id}/board/entries`.
- Path params:
  - `agent_id`
  - `session_id`
- Query params:
  - `limit` optional
- Returns `turns`.

`GET /api/v1/agent/{agent_id}/sessions/{session_id}/signals`
- Returns the session's signal surface for one agent.
- Path params:
  - `agent_id`
  - `session_id`
- Query params:
  - `limit` optional
- Returns:
  - `agent_id`
  - `session_id`
  - `definitions`: map keyed by signal name describing the runtime's built-in signals
  - `turns`: chronological per-turn signal payloads with `trace_id`, `created_at`, and `signals`
- Notes:
  - `definitions` is always returned, even when the session has no turns.
  - `turns[*].signals` contains the persisted per-turn values and may be `{}`.

`POST /api/v1/agent/{agent_id}/sessions/{session_id}/compact`
- Writes the conversation's board summary. Only `companion` compacts; any
  other agent returns `400 INVALID_REQUEST`, since it keeps no history.
- Path params:
  - `agent_id`
  - `session_id`
- Body: `CompactSessionRequest`
- Returns:
  - `summary_text`
  - `trace_id`

`GET /api/v1/agent/{agent_id}/session/{session_id}/trace/{trace_id}/reasoning`
- Returns the compact CLI-style reasoning trace for one trace.
- Requires observability to be enabled because it reads runtime event logs.
- Path params:
  - `agent_id`
  - `session_id`
  - `trace_id`
- Returns:
  - `status`
  - `assistant_blocks` — structured content blocks from the terminal response (same shape as `response_payload.assistant_blocks` on `request.completed`); empty list when the provider does not emit blocks
  - `steps` — each step includes:
    - `assistant_text` — flat text extracted from the LLM response for this step
    - `assistant_blocks` — structured content blocks for this step, including `thinking` blocks from extended-thinking models; empty list when absent
    - `tool_calls`, `token_usage`, `think_duration_ms`, `act_duration_ms`, `total_duration_ms`
  - `summary`
  - `source`
  - `agent_id`
  - `session_id`
  - `trace_id`

### Workflows

`GET /api/v1/workflow`
- Lists registered host workflows.
- Returns catalog summaries with `workflow_id`, display fields, step counts,
  a step preview, history availability, and the latest stored run.

`GET /api/v1/workflow/{workflow_id}`
- Returns the complete registered definition: workflow input schema, metadata,
  and ordered step schemas and execution details.

`POST /api/v1/workflow/{workflow_id}/run`
- Starts a workflow run.
- Path params:
  - `workflow_id`
- Body fields:
  - `dedup_key` optional string
  - `input` optional JSON object
  - `max_attempts` optional, 1 to 5 (default 1): attempts each step gets
    before the run fails.
  - `origin_session_id` optional: when the run ends, the host posts its exit
    event to this session. Agent steps always run in the run's own session.
  - `app_id` and `policy_id`: the app the run acts for and the policy it runs
    under. Both are required when the workflow has an `AgentStep`, a
    `SandboxCodeStep`, or a
    `CodeStep` that declares `agent_ids` (`400 APP_AND_POLICY_REQUIRED`
    otherwise); `400 INVALID_APP_ID` or `INVALID_POLICY_ID` when malformed,
    `404 POLICY_NOT_FOUND` for an unknown policy. The run keeps a snapshot of
    the policy, every agent step submits under them, and a resumed run keeps
    both.
- Any other field is `422`. A run goes once; to repeat it, create a schedule.
- Returns:
  - `run_id`
  - `workflow_id`
  - `status`

`POST /api/v1/workflow/{workflow_id}/schedules`
- Schedules the workflow: a new run at each time of a cron expression.
- Body fields:
  - `cron` required: 5 fields (minute hour day-of-month month day-of-week),
    read in UTC. Mash converts no time zones.
  - `until` optional epoch seconds: no run is due after it. Cron times at
    least 5 minutes apart; cron times less than an hour apart need an
    `until` at most 24 hours away (`400 WORKFLOW_SCHEDULE_INVALID`).
  - `run_now` optional, default `false`: start the first run at once instead
    of at the first cron time.
  - `input`, `max_attempts`, `app_id`, `policy_id`, `dedup_key` as for a run.
    A `dedup_key` admits one active or paused schedule per workflow and key
    (`409 WORKFLOW_DUPLICATE_SCHEDULE`, with the open one's `schedule_id`).
  - `origin_session_id` optional: the session its reports go to. A run
    reports when its last step outputs `notify: true` or it fails; the
    schedule reports when it ends.
- The workflow's last step must output `done`, `notify` or both
  (`400 WORKFLOW_DEFINITION_INVALID`). `done: true` ends the schedule. Each
  run is due at the first cron time after the previous one ended, starts
  from its last output, and reads the policy when it starts. Three failed
  runs in a row pause the schedule.
- Returns the schedule, as `GET /api/v1/workflow-schedules/{schedule_id}`.

`GET /api/v1/workflow-schedules`
- Lists schedules newest first, as `{schedules, limit, offset, has_more}`.
- Query params: `workflow_id`, `origin_session_id`, `status` (`active`,
  `paused`, `ended`), `limit` (default `50`, up to `200`), `offset`.
- A schedule has `schedule_id`, `workflow_id`, `cron`, `until`, `status`,
  `end_reason` (`done`, `until`, `cancelled`, `failed`), `next_fire_at`,
  `fires`, `failures` (in a row), `last_run_id`, `last_output`,
  `workflow_input`, `max_attempts`, `dedup_key`, `origin_session_id`,
  `app_id`, `policy_id`, `created_at` and `ended_at`.

`GET /api/v1/workflow-schedules/{schedule_id}`
- One schedule, with its 20 newest `runs` (run summaries) and the
  `definition` its runs copy. `404 WORKFLOW_NOT_FOUND` for an unknown id.

`PATCH /api/v1/workflow-schedules/{schedule_id}`
- Body: any of `cron`, `until`, `input`, `max_attempts`; a field left out
  keeps its value, and `until: null` removes the end. The result must stay
  within the cron bounds (`400 WORKFLOW_SCHEDULE_INVALID`) and the input must
  pass the workflow's contract (`422`). A new input replaces the old one whole
  and the next run starts from it, not from the last run's output. An active
  schedule waiting for its next run is due at the new cron's next time; a
  paused one stays paused. An empty body or a null `cron`, `input` or
  `max_attempts` is `400`; an ended schedule is `409 WORKFLOW_SCHEDULE_ENDED`.
  Returns the schedule.

`POST /api/v1/workflow-schedules/{schedule_id}/pause`
- Stops the schedule firing; a run in flight finishes. Returns the schedule.

`POST /api/v1/workflow-schedules/{schedule_id}/resume`
- Fires the schedule again from the first cron time after now; cron times
  missed while paused are skipped. A schedule resumed after its `until` ends.
  Returns the schedule.

`POST /api/v1/workflow-schedules/{schedule_id}/cancel`
- Ends the schedule and stops its run in flight at the next step boundary.
  An ended schedule is returned as it is. Pausing or resuming an ended one is
  `409 WORKFLOW_SCHEDULE_ENDED`.

`GET /api/v1/workflow/{workflow_id}/runs`
- Lists previous run summaries for one workflow.
- Path params:
  - `workflow_id`
- Query params:
  - `status` optional public status filter
  - `start_time`, `end_time` optional creation-time bounds
  - `limit` optional, default `50`, clamped to `1..200`
  - `offset` optional, default `0`
  - `sort_desc` optional, default `true`
- Returns `workflow_id`, summary `runs`, and `limit`, `offset`, and `has_more`.
  A summary has the run's id, workflow, dedup key, status, schedule id,
  origin session, times and error.
- Does not include the run result; call the run detail endpoint for it.

`GET /api/v1/workflow-runs`
- Lists run summaries across every workflow, composed ones included, in the
  same shape as the per-workflow list (without `workflow_id` at the top).
- Query params: the per-workflow list's, and `origin_session_id` optional,
  which keeps the runs that session started, and `schedule_id` optional,
  which keeps the runs that schedule fired.

`GET /api/v1/workflow/{workflow_id}/runs/{run_id}`
- Returns one workflow run with immutable `workflow_input`, `origin_session_id`, `app_id`, `policy_id`,
  `schedule_id`, `max_attempts`, the `result`, the step snapshots in step
  order, the stored
  `definition` it runs (code steps as references, with their schemas while
  still registered) and `agent_session_id`, the session its agent steps share.
- Path params:
  - `workflow_id`
  - `run_id`

`POST /api/v1/workflow/{workflow_id}/runs/{run_id}/resume`
- Resumes a failed or cancelled one-off run under the same run id. A
  completed run, and a run a schedule fired, is `409
  WORKFLOW_RESUME_NOT_SUPPORTED`: a schedule's next run is its retry.

`POST /api/v1/workflow/{workflow_id}/runs/{run_id}/cancel`
- Cancels a run that hasn't ended: a queued run at once, a running one at its
  next step boundary. A one-off run's `cancelled` exit event goes to its
  origin session. A run that already ended is returned as it is. Cancelling
  a schedule's run leaves the schedule as it is.
- Returns `run_id`, `workflow_id`, `status`.

`GET /api/v1/workflow/{workflow_id}/runs/{run_id}/step-events`
- Returns the persisted step lifecycle audit, including code steps.

`GET /api/v1/workflow/{workflow_id}/runs/{run_id}/events`
- Server-Sent Events stream for step lifecycle and terminal workflow events.
  Events go out as the run's steps record them; a quiet stream gets a
  `: keep-alive` comment every 15 seconds.
- Path params:
  - `workflow_id`
  - `run_id`

### Feedback

Feedback is stored in the `runtime_feedback` table next to the runtime event log.

`POST /api/v1/feedback`
- Records one piece of user feedback with its session context.
- Body fields:
  - `agent_id` required
  - `message` required
  - `feedback_type` optional, default `text`
  - `session_id`, `request_id`, `trace_id` optional context
  - `context` optional JSON object for anything else worth keeping
- Returns:
  - `feedback`: the stored record, including the assigned `feedback_id`, `created_at` and the host's `host_id`

`GET /api/v1/feedback`
- Lists feedback for one agent, most recent first.
- Query params:
  - `agent_id` required
  - `after` required unix timestamp; only records created after it are returned (pass `0` to read from the beginning)
  - `before` optional unix timestamp upper bound
  - `session_id` optional
  - `feedback_type` optional
  - `q` optional full-text query over the message: every word must match, best first
  - `limit` optional, server default, clamped to `1..1000`
- Returns:
  - `feedback`: list of stored records
  - `agent_id`, `after`, `before`, `limit`

### Evals

Read/manage surface for synthetic evals (see `src/mash/evals/README.md` for the
data model). These endpoints
require a configured `MASH_DATABASE_URL`; without one every route returns `503
EVALS_NOT_AVAILABLE`. Generation and scoring are not HTTP-native: they run as
the `gen-synthetic-evals` and `run-experiment` workflows through the normal
`POST /api/v1/workflow/{workflow_id}/run` route.

`GET /api/v1/evals`
- Lists evals, most recent first.
- Query params:
  - `limit` optional, default 50, clamped to `1..200`
  - `offset` optional, default 0
- Returns:
  - `evals`: list of eval records (`eval_id`, `host_id` of the boot that generated it, `user_guidance`, `dataset_id`, `rubric_id`, `created_at`)
  - `total`: count of returned records

`GET /api/v1/evals/{eval_id}`
- One eval with its full dataset and rubric.
- Returns:
  - `eval`: the eval record
  - `rows`: dataset rows (`row_id`, `input`, `scenario_description`, `sampling_category`, `expected_behavior`)
  - `rubric`: scoring rubric (`global_scoring_prompt`, weighted `criteria`)
  - `locked`: true once the eval has at least one experiment
- `404 EVAL_NOT_FOUND` for unknown ids.

`DELETE /api/v1/evals/{eval_id}`
- Deletes the eval with its dataset, rubric, experiments, and runs.
- Returns `eval_id` and `deleted: true`; `404 EVAL_NOT_FOUND` for unknown ids.

`PUT /api/v1/evals/{eval_id}/rubric`
- Replaces the rubric criteria while the eval is unlocked.
- Body fields:
  - `criteria` required non-empty list of criterion objects (`name`, `description`, `weight`, `scoring_prompt`, optional `scale_min`/`scale_max`)
- Returns the updated `rubric`.
- `409 EVAL_LOCKED` once the eval has experiments — results stay comparable
  because the measure can no longer change; generate a new eval instead.

`GET /api/v1/evals/{eval_id}/experiments`
- Lists experiments for one eval, most recent first.
- Query params:
  - `limit` optional, default 20, clamped to `1..100`
  - `offset` optional, default 0
- Returns:
  - `experiments`: experiment records (`experiment_id`, `status`, `host_composition`, `agent_spec_snapshot`, `created_at`, `completed_at`)
  - `total`: count of returned records

`GET /api/v1/evals/{eval_id}/experiments/{experiment_id}`
- One experiment with aggregate results.
- Returns:
  - `experiment`: the experiment record, including the host's members and per-agent spec snapshot captured at run start
  - `aggregate`: `mean_score`, per-criterion means, run counts, and `operational` cost rollups (latency, steps, tokens including cache read/write, LLM/tool calls, steps of the agents the companion ran)
- `404 EXPERIMENT_NOT_FOUND` for unknown ids.

`GET /api/v1/evals/{eval_id}/experiments/compare`
- Side-by-side comparison of two experiments on the same eval.
- Query params:
  - `baseline` required experiment id
  - `control` required experiment id
- Returns paired per-row runs, score and operational deltas, and the agent-spec
  diff between the two snapshots (`diff_agent_specs`).

`GET /api/v1/evals/{eval_id}/experiments/{experiment_id}/runs`
- Per-row results for one experiment.
- Query params:
  - `limit` optional, default 100, clamped to `1..500`
  - `offset` optional, default 0
- Returns:
  - `runs`: one record per dataset row — `input`, `actual_output`, `weighted_score`, per-criterion `scores` with rationales, `session_id` (links the row's execution to the telemetry surface), `error` when the row could not be scored, and `metrics` (per-row operational cost)
  - `total`: count of returned records

### Cortex

Mounted only when the host is built with `HostBuilder.enable_cortex()`. Entries an app
creates or edits are pinned (`origin: app`); `cortex-build` never changes or
deletes them. See `src/mash/agents/cortex/README.md`.

`GET /api/v1/cortex/apps/{app_id}`
- Returns `app_id`, `profile`, `built_through`, `version`, `entry_count`, `updated_at`.

`GET /api/v1/cortex/apps/{app_id}/entries`
- Query: optional `q` (every term in topic and content), `origin` (`build` or
  `app`), `limit` (1-200, default 50), `after` (the previous page's `next`).
- Returns `entries` newest first and `next`.

`POST /api/v1/cortex/apps/{app_id}/entries`
- Body: `topic`, `content`. Creates an `app` entry, and the app's row if missing.
- Returns `entry` and the app's new `version`.

`PATCH /api/v1/cortex/apps/{app_id}/entries/{entry_id}`
- Body: `topic` and/or `content`. The entry becomes `app`.
- Returns `entry` and `version`.

`DELETE /api/v1/cortex/apps/{app_id}/entries/{entry_id}`
- Returns `deleted` and `version`.

`DELETE /api/v1/cortex/apps/{app_id}`
- Deletes the app's profile and entries and resets the build watermark.

Errors: `404 CORTEX_NOT_FOUND` for an unknown app or entry, `400 INVALID_APP_ID`.

### Browsers

Present on every host; `503 BROWSER_UNAVAILABLE` when it has no browsers.

`GET /api/v1/browser/policies/{policy_id}/sites`
- Returns `{policy_id, sites}`: each `{domain, cookies}` the policy's browser
  profile holds cookies for, which is where someone signed in. Starts the
  browser if it is stopped.

`DELETE /api/v1/browser/policies/{policy_id}/sites/{domain}`
- Signs the policy's browser out of `domain` and its subdomains: deletes their
  cookies and clears their storage. Returns `{policy_id, domain, cookies}` with
  the number deleted.

`DELETE /api/v1/browser/policies/{policy_id}`
- Stops the policy's browser and deletes its volume, profile included. Returns
  `{policy_id, deleted: true}`. `DELETE /api/v1/policies/{policy_id}` does this
  too, with the sandbox and the policy.

### Observability

Memory search uses the target agent's `memory_store`.

The trace analysis route serves the OpenTelemetry projection from
`mash/otel/projection.py`. When `OTEL_EXPORTER_OTLP_ENDPOINT` (or a per-signal
traces, logs or metrics endpoint) is set and `mashpy[otel]` is installed, the
host also runs `mash/otel/exporter.py`: it tails `runtime_event_log`, exports a
request when its `invoke_agent.end` is stored (spans, log records, and the
`gen_ai.client.token.usage` and `gen_ai.client.operation.duration` metrics),
exports a workflow run when it finishes, and keeps its position in
`otel_export_cursor`. Its first run starts at the end of the log, so what
finished before the endpoint was set is not exported. `OTEL_SERVICE_NAME` sets `service.name`;
`MASH_OTEL_CAPTURE_CONTENT=1` adds prompts, completions, tool I/O and error
messages, which can quote inputs; without it a failed span keeps its
`error.type` and no message.

`GET /api/v1/telemetry/events`
- Reads recent canonical runtime events for one agent.
- Query params:
  - `agent_id` required
  - `session_id`, `trace_id` optional filters
  - `limit` optional, clamped to `1..20000`
- Returns:
  - `events` (each carries `host_id`, the host boot that wrote it)
  - `source`
  - `agent_id`
  - `session_id`, `trace_id`
  - `limit`

`POST /api/v1/telemetry/command-events`
- Ingests one CLI command lifecycle event from the REPL into the agent's runtime
  event log. The remote shell posts these best-effort as `/commands` run.
- Body fields:
  - `agent_id` required
  - `event_type` required, must start with `command.` (e.g. `command.start`,
    `command.complete`, `command.error`)
  - `session_id`, `trace_id` optional context; the host stamps its own `host_id`
  - `command_name`, `args`, `duration_ms`, `error` optional command detail
  - `ts` optional unix timestamp; defaults to ingest time
- Returns:
  - `event`: the stored runtime event (command detail lives under `payload`)
- Errors:
  - `400 INVALID_EVENT_TYPE`: `event_type` does not start with `command.`

`GET /api/v1/telemetry/command-events`
- Lists CLI command events for one agent, most recent first.
- Query params:
  - `agent_id` required
  - `session_id` optional
  - `limit` optional, clamped to `1..2000`
- Returns:
  - `events`: runtime events with `event_type` prefixed `command.`; each carries
    `command_name`, `args`, `duration_ms`, and `error` under `payload`
  - `source`, `agent_id`, `session_id`, `limit`

`GET /api/v1/telemetry/sessions`
- Rolls up sessions from their requests (`runtime_request`), most recent
  activity first. A session is the container for traces; its owner is the
  agent of its first request (the companion for a host chat session). Traces
  within a session may run on other agents: the agents the companion routed
  to in a conversation, or cross-agent workflow tasks.
  Activity is the latest lifecycle or model-call event of any request.
- Query params:
  - `agent_id` optional; when set, scopes to sessions the agent ran a request in, its runs as a child included
  - `workflow_id` optional; when set, scopes to sessions where that workflow ran
  - `limit` optional, clamped to `1..2000`
- Returns:
  - `sessions`: list of `{ session_id, owner_agent_id, host_id, started_at, latest_event_at, trace_count, total_tokens, cache_read_tokens, cache_write_tokens }`
  - `source`, `agent_id`, `limit`

`GET /api/v1/telemetry/traces`
- Lists recent traces, most recently active first. A trace is one request's:
  the page is picked from `runtime_request` and only its requests' events are
  read.
- Query params:
  - `agent_id` or `session_id` required (at least one). With only `session_id`,
    lists that session's traces across every executing agent.
  - `limit` optional, default `5`, clamped to `1..100`
- Returns:
  - `traces`: list of `{ trace_id, session_id, host_id, agent_id, workflow_id, workflow_run_id, started_at, latest_event_at, latest_event_id, event_count }` — `agent_id` is the executing agent; `workflow_id`/`workflow_run_id` are set when the trace was issued by a workflow task
  - `agent_id`, `session_id`
- Errors:
  - `400 INVALID_REQUEST`: neither `agent_id` nor `session_id` was provided

`GET /api/v1/telemetry/usage`
- Time-bucketed usage aggregation for one agent, ordered by bucket ascending.
- Query params:
  - `agent_id` required
  - `session_id` optional
  - `bucket` optional, `hour` or `day` (default `day`)
  - `from_ts` optional unix-seconds lower bound (inclusive)
  - `to_ts` optional unix-seconds upper bound (exclusive)
- Returns:
  - `buckets`: list of `{ bucket_start, request_count, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, tool_error_count }`
  - `agent_id`, `session_id`, `bucket`, `from_ts`, `to_ts`
- Errors:
  - `400 INVALID_BUCKET`: `bucket` is not `hour` or `day`

`GET /api/v1/telemetry/trace/analysis`
- Returns the trace's OpenTelemetry projection and the latency analysis built
  on it. The projection is the same spans and log records the OTLP exporter
  sends, and spans still open while the request runs.
- Query params:
  - `agent_id` required
  - `session_id` required
  - `trace_id` required
- Returns:
  - `analysis`: timing breakdown, tool stats, step breakdown, slowest operations
  - `projection`: `{ trace_id, resource, semconv_version, root, span_count, log_count }`;
    `root` is the `invoke_agent` span, each span with `span_id`, `name`
    (`chat <model>`, `execute_tool <tool>`, `mash.step <n>`), `kind`, `start_time`,
    `end_time` (null while open), `duration_ms`, `status`, `attributes`, `logs`
    and `children`
  - `request_id`
  - `status`, `total_duration_ms`
  - `tokens`: `{ input_tokens, output_tokens, cache_read_tokens, cache_write_tokens }`
  - `counts`: `{ step_count, tool_call_count, tool_error_count, event_count }`
- Errors:
  - `404 TRACE_NOT_FOUND`: no events found for the given trace

`GET /api/v1/telemetry/messages`
- A session's latest messages, newest first, each with every request it took:
  the companion's decisions and the agents they routed to.
- Query params:
  - `session_id` required
  - `limit` optional, counts messages, default `5`, clamped to `1..100`
- Returns:
  - `messages`: list of `{ request_id, message, status, started_at, duration_ms, tokens, requests }`.
    `request_id` is the first companion request's, the event's `request_id`.
    `status` is `in_progress`, `completed`, `error` or `cancelled`. `duration_ms`
    is from the first request's start to the last one's end.
  - `requests`, in order: `{ request_id, agent_id, trace_id, status, started_at, duration_ms, step_count, tool_call_count, tool_error_count, tokens }`.
    Pass `agent_id` and `trace_id` to `/telemetry/trace/analysis` for one's breakdown.
  - `tokens`: `{ input_tokens, output_tokens, cache_read_tokens, cache_write_tokens }`.
    `input_tokens` counts cached input for every provider here. Elsewhere it is
    as the provider reports it, and Anthropic leaves cached input out.
  - `session_id`
- Errors:
  - `400 INVALID_REQUEST`: `session_id` is blank

`GET /api/v1/telemetry/memory/search`
- Searches observability memory records.
- Query params:
  - `q` required non-empty string
  - `agent_id` required non-empty string
  - `session_id` optional
  - `limit` optional, clamped to `1..50`
- Returns:
  - `results`
  - `agent_id`
  - `session_id`
  - `query`
  - `limit`

## Error Cases Worth Remembering
- `401 UNAUTHORIZED`: missing or wrong API key
- `404 AGENT_NOT_FOUND`: unknown `agent_id`
- `503 AGENT_UNAVAILABLE`: the agent's server could not be reached, for example because its process is restarting
- `503 SESSIONS_UNAVAILABLE`: session reads for an agent that overrides `build_memory_store()`; the host reads sessions from its shared memory store only
- `400 INVALID_REQUEST`: blank required path/body values after trimming
- `503 MEMORY_SEARCH_UNAVAILABLE`: memory search unavailable for the target agent
- `400 SEARCH_VALIDATION_ERROR`: invalid memory search arguments
- `503 SEARCH_UNAVAILABLE`: search backend not available
- `500 SEARCH_FAILED`: unexpected memory search failure
- `400 INVALID_STRUCTURED_OUTPUT`: `structured_output` is neither a dict nor a Pydantic-serialized schema
- `400 INVALID_AGENT_WORKFLOW`: workflow validation failed (duplicate task ids, missing `task_message` fields, agent not registered, etc.)
- `404 REQUEST_NOT_FOUND`: unknown `request_id`, or a request accepted for another agent than the one in the path, on the request routes
- `404 EVENT_NOT_FOUND`: no such event in the session
- `404 POLICY_NOT_FOUND`: an event or workflow run names a policy that does not exist
- `409 SESSION_POLICY_MISMATCH`: the session is bound to another policy by its first event
- `409 EVENT_TERMINAL`: cancelling an event that has ended
- `409 POLICY_IN_USE`: deleting a policy with a queued or running event
- `409 INTERACTION_CLOSED`: an answer to an interaction that another answer, a timeout or a cancel closed

## Source Of Truth
- App composition, auth, lifespan, and exception handlers live in [app.py](/Users/sid/Projects/mashpy/src/mash/api/app.py).
- Shared route helpers live in [routes/common.py](/Users/sid/Projects/mashpy/src/mash/api/routes/common.py).
- Agent/session routes live in [routes/agent.py](/Users/sid/Projects/mashpy/src/mash/api/routes/agent.py).
- Events routes live in [routes/sessions.py](/Users/sid/Projects/mashpy/src/mash/api/routes/sessions.py), over `EventService` in [sessions/service.py](/Users/sid/Projects/mashpy/src/mash/sessions/service.py).
  The board reads live there too, over `board`/`board_entries` in [runtime/sessions.py](/Users/sid/Projects/mashpy/src/mash/runtime/sessions.py).
- Policy routes live in [routes/policies.py](/Users/sid/Projects/mashpy/src/mash/api/routes/policies.py).
- Workflow routes live in [routes/workflow.py](/Users/sid/Projects/mashpy/src/mash/api/routes/workflow.py).
- Telemetry routes live in [routes/telemetry.py](/Users/sid/Projects/mashpy/src/mash/api/routes/telemetry.py).
- The admin dashboard SPA routes live in [admin_ui.py](/Users/sid/Projects/mashpy/src/mash/api/admin_ui.py).
- The default host config lives in [config.py](/Users/sid/Projects/mashpy/src/mash/api/config.py).

## Verification Notes
- Route inventory cross-checked against `create_app(...).openapi()` plus the non-schema routes mounted on the FastAPI app.
- `http://127.0.0.1:8000/openapi.json` was not available during this update, so the live endpoint could not be fetched; the README was derived from the local app registration instead.

## Admin Thoughts

`GET /api/v1/telemetry/thoughts?agent_id=pilot` returns the latest 50 traces
containing nonempty exposed thought summaries. Omit `agent_id` for all agents.
The limit counts qualifying traces, not individual summaries; each selected
trace includes all its original summaries in chronological order. Unknown agents
return 404. Optional `trace_id` filtering applies before the limit so direct
links can retrieve older traces. The response echoes `agent_id` and `trace_id`.
Capture is always enabled for supported providers. Reading the feed does not
invoke a model.

The normal API authentication protects this endpoint and the bundled expression
assets at `GET /api/v1/telemetry/thoughts/expressions/{asset}` (catalog GIF/PNG
names only). Admin's Thoughts tab uses the same cookie as Logs and links back
to each exact trace; the Logs trace sidebar links back to its thoughts. The former generation POST and public `/mushy/{id}` routes
are removed. Thoughts reuses runtime events; the schema baseline has only its query index.
