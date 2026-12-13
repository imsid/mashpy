---
name: test
description: "Test local mash changes against a real Mash host (the pilot deployment in Docker) by driving the HTTP API, the CLI, and the runtime tables. Use after implementing a change, before opening the PR."
---

# SKILL: test

Test local mash changes against a real Mash host — the pilot deployment in
Docker — by driving it the way a user would: the HTTP API, the CLI, and the
runtime tables underneath.

Use this after implementing a change, before opening the PR. The unit suite
says the code does what you wrote; this says the deployment does what the user
asked for.

---

## Phase 1 — Ground yourself

Read the change before designing anything around it.

- If the work is on a feature branch, read the diff (`git diff main...HEAD`)
  and any design doc it implements. If the user named the behavior to test
  instead, read the code that implements it.
- Decide what is *material*: which behaviors a user could observe going wrong.
  Refactors with no observable surface do not need a live test.
- Learn how pilot exposes that surface. `src/pilot/spec.py` and
  `src/pilot/catalog/` say which agents exist (the `pilot` guide and the
  `builder`, plus masher's eval agents and the changelog workflow's agent),
  which tools each one registers, and which models back them.
  `GET /api/v1/agent`, `/api/v1/host` and `/api/v1/workflow` say what is
  actually deployed; the changelog workflow's id is `pilot-changelog`.
- Messages reach a host only as events: `POST /api/v1/sessions/<session_id>/events`
  with an `event_id`, `app_id`, `policy_id` and `message`. A
  session runs one event at a time; the rest wait `queued`. Every event on
  pilot's host runs on the built-in `companion`, which classifies it with
  one structured output call and routes it to `pilot`, `builder` or the
  changelog workflow. A routed request runs in the event's session, reads the
  conversation's board (the session's `memory_turns`), and writes one entry.
  There is no route that sends a message to one agent directly; a workflow
  run (`POST /api/v1/workflow/<id>/run`) is the other way work reaches an
  agent.
- Every agent runs as a subprocess of the host (`mash agent serve`) inside the
  host container, so its tools, MCP connections and logs live there; the host
  log prefixes each agent's lines with `[agent_id]`. The sandbox tools are
  different: every `run_code` call (and `sandbox_put`/`sandbox_get`, for a spec
  that declares file roots; pilot's agents declare none) acts in the
  sandbox of the request's policy, a `mash-sandbox-<key>` container (label
  `mash.sandbox.policy=<policy_id>`) the host starts through the Docker
  socket on first use, in `/home/agent/workspaces/<agent_id>`. Sandboxes run
  `mash-sandbox:pilot`, which compose builds from `Dockerfile.sandbox`. Users
  open what the code made at `http://127.0.0.1:8000/s/<link token>/...`.
- The browser tools act in the browser of the request's policy, a
  `mash-browser-<key>` container (label `mash.browser.policy`) the host
  starts on first use from `mash-browser:pilot` (`Dockerfile.browser`). Only
  `pilot` has them, on `https://imsid.github.io` and `https://github.com`.
- The policy owns the sandbox and the browser, and the app scopes memory and
  Cortex. Define each policy before an event names it
  (`PUT /api/v1/policies/<policy_id>`), and pick distinct policies per case
  when isolation matters.
- Every pilot agent is named by the `guide` host or a workflow, so disabling
  one returns `409 AGENT_IN_USE`. Testing a successful disable needs a host
  or agent you register for the test.

Model choice is part of grounding: an agent whose model cannot drive the path
you want to test will fail for reasons that have nothing to do with your
change. The companion's classifier and `pilot` run on Gemini (the
`GEMINI_API_KEY`); `builder` runs on OpenRouter. Each event costs one
classifier call. When a case needs only `run_code` and plain answers, word its
messages for `builder` ("Builder: ...") to keep Gemini use to that one call;
the browser tools need `pilot`. Prefer a model you have seen complete the
shape you need (a multi-turn tool loop, an interaction).

---

## Phase 2 — Write the plan and get it approved

Keep it to a handful of cases — the material behaviors, plus the one or two
edge cases most likely to be wrong. A long plan tests the framework, not the
change.

Present, per case:

- **What it exercises** — the behavior, in one line.
- **Verification method** — how you will observe it. Use the surface that
  actually proves the claim, and more than one when they can disagree:
  - **API** — targeted `curl` against `/api/v1/...`, including status codes and
    error bodies, and the event's SSE stream where termination is the point.
  - **CLI** — a REPL session for the flows a user reaches by typing.
  - **Tables** — `events` and `runtime_request` for an event and its
    requests, `runtime_event_log` for a request's lifecycle, plus
    `memory_turns` (the board), `workflow_runs` / `workflow_steps` or
    `runtime_feedback` when the case reaches them.
- **Success criteria** — the concrete observation that decides pass or fail,
  written before you run it. "The request completes" is not a criterion; "the
  routed request's last lifecycle event is `invoke_agent.end` with `status`
  `ok`, and the session's board has exactly one new entry, written by that
  agent" is.

Wait for approval before running anything.

---

## Phase 3 — Bring the stack up

Run compose from the repo root. `.env` needs `GEMINI_API_KEY`,
`OPENROUTER_API_KEY`, `MASH_HOST_SECRET` and `MASH_API_KEY`; compose refuses
to start without the last two. If `.env` lacks one, export it in the shell for
the run (`openssl rand -hex 32`) instead of editing `.env`.

```bash
docker compose -f docker-compose.pilot.yml up -d --build
```

Building the images is heavy (three images, Node, Chromium and mashpy's
dependencies), and
on a laptop it competes with everything else Docker runs. Ask the user before
the first build of a session, and mention other running stacks
(`docker ps`) they may want to stop.

Mash and pilot code is baked into the images, so a source change needs a
rebuild. A change only to the host side (`src/mash` outside the sandbox and
browser daemons, or `src/pilot`) needs only the `pilot` image:
`up -d --build pilot`. The agent processes restart with the host, but
sandboxes keep the image they were created from, so remove them too when the
change reaches the sandbox daemon, `Dockerfile.sandbox` or `run_code`'s
promises about the image (their volumes, the policies' files, are kept):

```bash
docker compose -f docker-compose.pilot.yml up -d --build sandbox-image browser-image pilot
docker rm -f $(docker ps -aq --filter label=mash.sandbox.policy)
```

Browsers likewise keep their image: remove them when the change reaches
`src/mash/browser` or `Dockerfile.browser` (their profiles are kept):

```bash
docker rm -f $(docker ps -aq --filter label=mash.browser.policy)
```

The repo itself is mounted read-only at `/home/agent/mashpy` in the host and
every sandbox, so edits to files the agents read need no restart.
**`restart` does not re-read `.env`**: an environment change needs
`up -d pilot`. Agent processes inherit the host's environment except
`MASH_HOST_SECRET` and `MASH_API_KEY`; sandboxes get
only their token, so `.env` never reaches bash. `down -v` wipes the database;
use it only when prior state is in the way, and say so, because it destroys
every earlier run you might still want to inspect.

The port opens before the host is ready, and on a cold start the agent
processes take a while to import the app, so wait on the API, not the
container. Every `/api/v1` route needs the API key:

```bash
KEY=$(grep -E '^MASH_API_KEY=' .env | cut -d= -f2- | tr -d '"')
until [ "$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $KEY" http://127.0.0.1:8000/api/v1/agent)" = 200 ]; do sleep 2; done
```

---

## Phase 4 — Run the cases

Run them one at a time and record the actual output of each — you are
collecting evidence, not just watching for green.

Write the shared helpers into your scratchpad and `source` them per Bash call,
since shell state does not persist between calls. Never print the key.

```bash
cd <repo root>
KEY=$(grep -E '^MASH_API_KEY=' .env | cut -d= -f2- | tr -d '"')
H=http://127.0.0.1:8000/api/v1
# every response is wrapped in {"data": ...}; errors are {"error":{"code",...}}
api() { curl -s -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' "$@"; }
put_policy() { api -X PUT $H/policies/$1 -d '{"sandbox": true}'; }
# post <policy> <session> <event> <message>: one event on pilot's host
post() {
  api -X POST $H/sessions/$2/events -d "$(python3 -c 'import json,sys
print(json.dumps({"event_id": sys.argv[3], "app_id": "app-test",
                  "policy_id": sys.argv[1], "message": sys.argv[4]}))' "$1" "$2" "$3" "$4")"
}
# wait_event <session> <event>: until it is completed, failed or cancelled
wait_event() {
  for i in $(seq 1 300); do
    st=$(api $H/sessions/$1/events/$2 | python3 -c 'import json,sys;print(json.load(sys.stdin)["data"]["status"])')
    case $st in completed|failed|cancelled) echo $st; return;; esac; sleep 2
  done; echo "still $st"
}
q() { docker compose -f docker-compose.pilot.yml exec -T db psql -U mash -d mash_pilot -A -F'|' -c "$1"; }
```

The surfaces:

```bash
# API: an event, its state, its stream (resume with ?after=<last id>), cancel
post p-test s-1 e-1 'Builder: reply with exactly: hello'
api $H/sessions/s-1/events/e-1
api -N "$H/sessions/s-1/events/e-1/stream"
api -X POST $H/sessions/s-1/events/e-1/cancel
api $H/agent/<agent>/request/<request_id>/status

# CLI — run it inside the host container (it has the API key); the host's
# `pilot` binary may be a stale install. Piped stdin works, so a REPL session
# is scriptable: each line is one message or command, run to its end before
# the next is read. HOME is /tmp because the REPL keeps its history under
# ~/.mash/history.
printf '/agents\n/exit\n' | docker compose -f docker-compose.pilot.yml exec -T -w /tmp -e HOME=/tmp pilot pilot repl --app-id app-test --policy-id p-test --session-id <fresh>

# Sandboxes — list them, then inspect a policy's files the way the agent's
# code sees them. docker exec copies the container's env (the sandbox token
# included), so check what the code's environment holds through a run_code
# call, not docker exec.
# `mash sandbox ls/stop/shell` ask the host's API; in the host container the
# key is in the environment, so only the URL is needed. `shell` needs the host
# started with MASH_SANDBOX_SHELL=1 and a terminal (exec -it).
docker compose -f docker-compose.pilot.yml exec -T pilot mash sandbox ls --api-base-url http://127.0.0.1:8000
# each agent has its own uid, from the root-only map on the volume
sb=$(docker ps -q --filter label=mash.sandbox.policy=<policy_id>)
docker exec $sb cat /home/agent/workspaces/.mash/uids.json
docker exec -u <uid>:<uid> -w /home/agent/workspaces/<agent_id> $sb ls -la

# Agent processes — the host image has no ps or kill; read /proc and signal
# from python (e.g. to kill one and watch the host restart it)
docker compose -f docker-compose.pilot.yml exec -T pilot sh -c \
  'for f in /proc/[0-9]*/cmdline; do tr "\0" " " <$f | grep -q -- "--agent <agent_id>" && basename $(dirname $f); done'
docker compose -f docker-compose.pilot.yml exec -T pilot python -c "import os,signal;os.kill(<pid>,signal.SIGKILL)"

# Tables: an event's requests (the companion's, then the one it routed), a
# request's lifecycle, the session's board
q "select request_id,agent_id,status,started_by,parent_request_id,recoveries from runtime_request where session_id='s-1' order by started_at"
q "select seq,event_type,left(payload::text,160) from runtime_event_log where request_id='<id>' order by seq"
q "select seq,agent_id,left(user_message,60),left(agent_response,60) from memory_turns where session_id='s-1' order by seq"
```

Events are asynchronous: wait for the event to end, then read its requests.
Three records describe the outcome: the event's `status`, each request's
`status` (`api $H/agent/<agent>/request/<id>/status`, read from
`runtime_request`), and the terminal event in each request's log. The
companion's request ends `ok` with `routed` in its response metadata when it
hands the message on; the event's outcome is the routed request's. **Check all
three when a case touches the lifecycle — a divergence between them is itself
a finding.**

### Case: sandbox code execution

Use this when a change touches the sandbox tools, the daemon, the relay, the
links or the sandbox image. It drives the path a user cares about: data the
agent has goes into the sandbox, code the model writes analyses it, and the
user opens the result at a link. Word the message for `pilot` (Gemini): it
drives multi-call tool loops reliably. `builder` works too, on OpenRouter.

1. Ask for the analysis and a page, under a fresh policy. The data goes in
   the message: pilot's agents declare no file roots, so they have no
   `sandbox_put`.

   ```bash
   put_policy p-code-1
   post p-code-1 s-code-1 e-1 "$(printf 'Here is a CSV:\nregion,product,units,price\nwest,widget,12,2.50\neast,widget,7,2.50\nwest,gadget,3,10.00\nnorth,gadget,5,10.00\neast,gizmo,9,4.00\nLoad it into a SQLite database in your sandbox, compute revenue (units*price) by region, and build an HTML page with a table and a bar chart of it. Give me the link.')"
   wait_event s-code-1 e-1
   # revenue by region: west 60.00, east 53.50, north 50.00
   ```

2. Verify, with criteria fixed before running:
   - **Route** (tables): the companion's request routed to `pilot`; the
     routed request is in `s-code-1` with `parent_request_id` = the
     companion's.
   - **Tools** (event log of the routed request): `run_code` calls only; no
     `sandbox_put`, `sandbox_get` or `bash`; the last lifecycle event is
     `invoke_agent.end` with `status` `ok`.
   - **Files** (sandbox): a `.db` file and an `.html` file in
     `/home/agent/workspaces/pilot` of `p-code-1`'s sandbox; `sqlite3` on the
     db returns the three totals.
   - **Link** (HTTP): the event's response text holds a
     `http://127.0.0.1:8000/s/<token>/files/pilot/<name>.html` URL. `curl -i`
     on it returns `200`, `text/html`, the `Content-Security-Policy: sandbox`
     header, and a body with 60, 53.5 and 50. The same path under a forged
     token, or under another policy's token, returns `404`.
   - **Server** (HTTP): a follow-up event in the same session, "Serve that
     page from a web server on port 8050 and give me its link", yields a
     `.../s/<token>/ports/8050/` URL that returns `200` with the page.
   - **Isolation**: an event under policy `p-code-2` asking "list the files
     in your sandbox folder" sees none of `p-code-1`'s files.

### Case: browser use

Use this when a change touches the browser tools, the daemon, the relay, the
live view or the browser image. Pilot searches public pages, so no sign-in is
needed. Use a fresh policy, so the case also covers starting the browser.

1. Ask for a docs search and a summary:

   ```bash
   put_policy p-web-1
   post p-web-1 s-web-1 e-1 'Search the Mash docs site for "sandbox" and summarize what the pages you find say. Cite their URLs.'
   wait_event s-web-1 e-1
   ```

   To watch it, run `mash browser view p-web-1` in the host container while
   the event runs and open the link it prints.

2. Verify, with criteria fixed before running:
   - **Tools** (event log of the routed `pilot` request): `browser_navigate`
     to `https://imsid.github.io/mashpy/`, then typing into the search box
     (`browser_type`, `browser_fill_form` or `browser_press_key`), then
     `browser_snapshot` or a click on a result. There are no `run_code`
     calls, and the last lifecycle event is `invoke_agent.end` with `status`
     `ok`.
   - **Browser** (CLI): `mash browser ls` shows a running browser for
     `p-web-1` and none for policies that have not browsed.
   - **Answer**: it cites `https://imsid.github.io/mashpy/...` URLs that
     return `200` with `curl`, and what it says about them is on those pages.
   - **GitHub**: a follow-up event in the same session, "Search the GitHub
     issues of imsid/mashpy for \"browser\" and summarize the open ones.",
     gets answered with issue or pull request numbers that
     `gh issue view <n> -R imsid/mashpy` (or `gh pr view`) confirms.
   - **Sites**: "Open https://example.com and tell me its title." gets a
     tool error refusing the site, and no tool result in the event log holds
     that page's text.

Signing in is out of this case, since it needs a person at the live view.
To exercise `browser_handoff` by hand, ask pilot for a GitHub code search,
which asks a signed-out browser to sign in. In the REPL, pilot gives you the
live-view link and waits for Enter.

### Case: session queues and cancel

Use this when a change touches the event API, the session queue
(`EventService`, the `sessions` and `events` tables), the event stream, cancel,
recovery after a host restart, the `/h2a` relay, or the REPL's queue and
cancel keys. A session runs one event at a time; an event posted while another
runs waits as `queued`. Every event runs on the companion, which routes it to
one of the host's agents in the same session.

Pilot has no sleep tool, so a long-running event asks for `sleep N` through
`run_code`, with a `timeout` above N. Word it for `builder` ("Builder: ..."):
it runs on OpenRouter and has `run_code`, so the only Gemini call per event is
the companion's classifier.

With the shared helpers sourced:

```bash
put_policy p-queue
SLEEP='Builder: use run_code to run the shell command `sleep 40` in your sandbox (timeout 90). When it finishes, reply with exactly: timer done'
q "select event_id,status,request_id,started_at,closed_at from events where session_id='s-q-1' order by seq"
q "select request_id,agent_id,status,started_by,parent_request_id,recoveries from runtime_request where session_id='s-q-1' order by started_at"
```

1. **Queue** (API, tables): `post p-queue s-q-1 e-1 "$SLEEP"`, then at once
   `post p-queue s-q-1 e-2 'Builder: reply with exactly: second'`. Check:
   - both posts return `202`; e-2's body has `status` `queued` and a
     `request_id` already (derived from the session and event ids);
   - `api $H/sessions/s-q-1/events/e-2` stays `queued` while e-1 is
     `running`, and e-2's `started_at` is not before e-1's `closed_at`;
   - each event has two `runtime_request` rows: the companion's
     (`started_by=user`) and the routed `builder` request
     (`started_by=companion`, `parent_request_id` = the companion's);
   - posting e-1 again returns `200` with the stored row, and no new
     `runtime_request` row appears.
2. **Stream** (API): `api -N $H/sessions/s-q-1/events/e-2/stream` while it is queued. The first frame is
   `event.queued`; then frames with `id:` lines, the companion's first and
   the routed request's after them with ids numbered on, ending at
   `request.completed`. Reconnecting with `?after=<an id in the middle>`
   returns only the frames after it and the same terminal frame.
3. **Cancel** (API, tables): in a fresh session, post a `$SLEEP` event
   and a second event behind it. Cancel the queued one with
   `api -X POST $H/sessions/<s>/events/<e>/cancel`: it is `cancelled` with no
   `runtime_request` rows. Once the running event's builder request has an
   `execute_tool.start` row, cancel it: within a few seconds the event is
   `cancelled`. The companion's request had already ended `ok` with
   `routed` in its response metadata; the builder request has one
   `invoke_agent.end`, with `status` `cancelled`, and none with `ok`. A second
   cancel returns `409 EVENT_TERMINAL`.
4. **Restart** (API, tables): in a fresh session, post a `$SLEEP` event and
   a second event behind it. Once the builder request has an
   `execute_tool.start` row for `run_code`,
   `docker compose -f docker-compose.pilot.yml restart pilot`. After the API
   is back: the first event ends `completed` with `timer done`; its builder
   request has `recoveries` 1, the interrupted `run_code` call ran again and
   has exactly one `execute_tool.end`, and each finished step has one
   `chat.end`. The second event then starts and completes. No event is stuck
   `queued` or `started`.
5. **REPL** (CLI): the queue keys need a terminal, so piped stdin cannot test
   them. Drive the REPL in a pty from the Mac with pexpect
   (`uv run --with pexpect python drive.py`), spawning
   `docker compose -f docker-compose.pilot.yml exec -it -w /tmp -e HOME=/tmp pilot pilot repl --app-id app-queue --policy-id p-queue --session-id <fresh>`.
   Strip ANSI codes before matching. Check:
   - typing a message while `$SLEEP` runs prints `queued: <message>` under
     the live row, and its event row is `queued`;
   - Up on the empty input (`child.send("\x1b[A")`) puts that message back
     in the input, and its event row turns `cancelled`;
   - Ctrl-C on the empty input (`child.sendcontrol("c")`) while the request
     runs prints `Request cancelled.`, and the event row is `cancelled`;
   - `/subagent` prints `Unknown command`.

---

## Phase 5 — Diagnose failures by reading

A failure is a lead, not a verdict. Before reporting anything, find the
mechanism in source: the mash code path, the server log
(`docker compose -f docker-compose.pilot.yml logs pilot --tail 100`), the
`[agent_id]` lines in it for one agent's process, the sandbox's own log
(`docker logs $(docker ps -q --filter label=mash.sandbox.policy=<policy_id>)`),
the browser's (the same with `mash.browser.policy`, which holds Chromium's and
Playwright MCP's output too), and where relevant the installed dependency
itself, which is importable in the container:

```bash
docker compose -f docker-compose.pilot.yml exec -T pilot python -c \
  "import inspect, httpx; print(inspect.getsource(httpx.AsyncClient.stream))"
```

Separate three things, and never let the first pass as the second:

- **Environment noise** — a flaky or unsuitable model, a missing key, a stale
  container. Re-run on a surface that avoids it.
- **A defect in the change under test** — cite file and line.
- **A pre-existing defect you happened to surface** — check whether the branch
  touched that code (`git log -- <path>`) before blaming the change.

When a fix follows, prove the test has teeth: confirm it fails against the
pre-fix code and passes after.

---

## Phase 6 — Report

Objective and evidence-first. For each case: what was verified, on which
surface, and the observation that settled it — not a restatement of the plan.

If everything passed, say so plainly and note what the tests do *not* cover.
For each finding, give the evidence, the file and line where the mechanism
lives, and what correct behavior would be; recommend a fix direction, and flag
when it is a design decision rather than a patch.

Finally, restore anything you changed to make testing possible — `.env`
overrides, temporary registrations, prompt tweaks — and say so explicitly.
Leave the stack running unless asked otherwise.
