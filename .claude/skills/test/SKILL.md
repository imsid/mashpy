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
  which tools each one registers, and which models back them. Every request
  to the `guide` host runs on the built-in `companion`, which classifies it
  and routes it to `pilot`, `builder` or the changelog workflow; a request to
  one agent goes to `/api/v1/agent/<id>/request`.
  `GET /api/v1/agent`, `/api/v1/hosts` and `/api/v1/workflow` say what is
  actually deployed; the changelog workflow's id is `pilot-changelog`.
- Every agent runs as a subprocess of the host (`mash agent serve`) inside the
  host container, so its tools, MCP connections and logs live there; the host
  log prefixes each agent's lines with `[agent_id]`. The sandbox tools are
  different: every `run_code` call (and `sandbox_put`/`sandbox_get`, for a spec
  that declares file roots; pilot's agents declare none) acts in the
  sandbox of the user the request acts for, a `mash-sandbox-<key>` container
  the host starts through the Docker socket on first use, in
  `/home/agent/workspaces/<agent_id>`. Sandboxes run `mash-sandbox:pilot`,
  which compose builds from `Dockerfile.sandbox`. Users open what the code made
  at `http://127.0.0.1:8000/s/<link token>/...`.
- The browser tools act in the browser of the request's user, a
  `mash-browser-<key>` container the host starts on first use from
  `mash-browser:pilot` (`Dockerfile.browser`). Only `pilot` has them, on
  `https://imsid.github.io` and `https://github.com`.
- Every request and every workflow run that reaches an agent carries a
  `user_id`. Pick distinct users per case when isolation matters.
- Every pilot agent is named by the `guide` host or a workflow, so disabling
  one returns `409 AGENT_IN_USE`. Testing a successful disable needs a host
  or agent you register for the test.

Model choice is part of grounding: an agent whose model cannot drive the path
you want to test will fail for reasons that have nothing to do with your
change. Check which provider backs each agent, and prefer one you have seen
complete the shape you need (a multi-turn tool loop, an interaction, a
companion routing call).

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
    error bodies, and the SSE event stream where termination is the point.
  - **CLI** — a REPL session for the flows a user reaches by typing.
  - **Tables** — `runtime_event_log` for the request lifecycle, plus
    `memory_turns`, `workflow_runs` / `workflow_steps`, `runtime_feedback`, or
    the `dbos` schema when the case reaches them.
- **Success criteria** — the concrete observation that decides pass or fail,
  written before you run it. "The request completes" is not a criterion; "the
  last lifecycle event is `invoke_agent.end` with `status` `ok`, and exactly
  one `memory_turns` row exists for its trace" is.

Wait for approval before running anything.

---

## Phase 3 — Bring the stack up

Run compose from the repo root. `.env` needs `GEMINI_API_KEY`,
`OPENROUTER_API_KEY` and `MASH_HOST_SECRET`; compose refuses to start without
the secret. If `.env` lacks it, export one in the shell for the run
(`openssl rand -hex 32`) instead of editing `.env`.

```bash
docker compose -f docker-compose.pilot.yml up -d --build
```

Building the images is heavy (three images, Node, Chromium and mashpy's
dependencies), and
on a laptop it competes with everything else Docker runs. Ask the user before
the first build of a session, and mention other running stacks
(`docker ps`) they may want to stop.

Mash and pilot code is baked into both images, so a source change needs a
rebuild. The agent processes restart with the host, but sandboxes keep the
image they were created from, so remove them too when the change reaches the
sandbox daemon, `Dockerfile.sandbox` or `run_code`'s promises about the image
(their volumes, the users' files, are kept):

```bash
docker compose -f docker-compose.pilot.yml up -d --build sandbox-image browser-image pilot
docker rm -f $(docker ps -aq --filter label=mash.sandbox.user)
```

Browsers likewise keep their image: remove them when the change reaches
`src/mash/browser` or `Dockerfile.browser` (their profiles are kept):

```bash
docker rm -f $(docker ps -aq --filter label=mash.browser.user)
```

The repo itself is mounted read-only at `/home/agent/mashpy` in the host and
every sandbox, so edits to files the agents read need no restart.
**`restart` does not re-read `.env`**: an environment change needs
`up -d pilot`. Agent processes inherit the host's environment except
`MASH_HOST_SECRET` and `MASH_API_KEY`; sandboxes get
only their token, so `.env` never reaches bash. `down -v` wipes the database;
use it only when prior state is in the way, and say so, because it destroys
every earlier run you might still want to inspect.

The port opens before the pool is ready, and on a cold start the agent
processes take a while to import the app, so wait on the API, not the
container:

```bash
until [ "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/api/v1/agent)" = 200 ]; do sleep 2; done
```

---

## Phase 4 — Run the cases

Run them one at a time and record the actual output of each — you are
collecting evidence, not just watching for green.

The three surfaces:

```bash
# API — every response is wrapped in {"data": ...}; errors are {"error":{"code",...}}
curl -s -X POST http://127.0.0.1:8000/api/v1/agent/<agent>/request \
  -H 'Content-Type: application/json' -d '{"message":"...","session_id":"s-1","user_id":"u-1"}'
curl -s http://127.0.0.1:8000/api/v1/agent/<agent>/request/<request_id>/status

# CLI — run it inside the host container; the host's `pilot` binary may be a
# stale install. Piped stdin works, so a REPL session is scriptable: each line
# is one message or command, run to its end before the next is read. HOME is
# /tmp because the REPL keeps its history under ~/.mash/history.
printf '/agents\n/exit\n' | docker compose -f docker-compose.pilot.yml exec -T -w /tmp -e HOME=/tmp pilot pilot repl --host guide

# Sandboxes — list them, then inspect a user's files the way the agent's code
# sees them. docker exec copies the container's env (the sandbox token
# included), so check what the code's environment holds through a run_code
# call, not docker exec.
docker compose -f docker-compose.pilot.yml exec -T pilot mash sandbox ls
# each agent has its own uid, from the root-only map on the volume
sb=$(docker ps -q --filter label=mash.sandbox.user=<user_id>)
docker exec $sb cat /home/agent/workspaces/.mash/uids.json
docker exec -u <uid>:<uid> -w /home/agent/workspaces/<agent_id> $sb ls -la

# Agent processes — the host image has no ps or kill; read /proc and signal
# from python (e.g. to kill one and watch the host restart it)
docker compose -f docker-compose.pilot.yml exec -T pilot sh -c \
  'for f in /proc/[0-9]*/cmdline; do tr "\0" " " <$f | grep -q -- "--agent <agent_id>" && basename $(dirname $f); done'
docker compose -f docker-compose.pilot.yml exec -T pilot python -c "import os,signal;os.kill(<pid>,signal.SIGKILL)"

# Tables
docker compose -f docker-compose.pilot.yml exec -T db psql -U mash -d mash_pilot -A -F'|' -c \
  "select seq,event_type,left(payload::text,160) from runtime_event_log where request_id='<id>' order by seq"
```

Requests are asynchronous: poll `status` until it leaves `pending`, then read
the events. `status` reports DBOS truth; the event log reports what clients
see. **Check both when a case touches request lifecycle — a divergence between
them is itself a finding.**

Write the shared helpers (submit, poll, psql) into your scratchpad and `source`
them per Bash call, since shell state does not persist between calls.

### Case: sandbox code execution

Use this when a change touches the sandbox tools, the daemon, the relay, the
links or the sandbox image. It drives the path a user cares about: data the
agent has goes into the sandbox, code the model writes analyses it, and the
user opens the result at a link. Use the `pilot` guide (Gemini): it drives
multi-call tool loops reliably.

1. Ask for the analysis and a page, for a fresh user. The data goes in the
   message: pilot's agents declare no file roots, so they have no
   `sandbox_put`.

   ```bash
   curl -s -X POST http://127.0.0.1:8000/api/v1/hosts/guide/request \
     -H 'Content-Type: application/json' -d '{"session_id":"s-code-1","user_id":"u-code-1",
     "message":"Here is a CSV:\nregion,product,units,price\nwest,widget,12,2.50\neast,widget,7,2.50\nwest,gadget,3,10.00\nnorth,gadget,5,10.00\neast,gizmo,9,4.00\nLoad it into a SQLite database in your sandbox, compute revenue (units*price) by region, and build an HTML page with a table and a bar chart of it. Give me the link."}'
   # revenue by region: west 60.00, east 53.50, north 50.00
   ```

2. Verify, with criteria fixed before running:
   - **Tools** (event log): `run_code` calls only; no `sandbox_put`,
     `sandbox_get` or `bash` in the request's tools; the last lifecycle event
     is `invoke_agent.end` with `status` `ok`.
   - **Files** (sandbox): a `.db` file and an `.html` file in
     `/home/agent/workspaces/pilot` of `u-code-1`'s sandbox; `sqlite3` on the
     db returns the three totals.
   - **Link** (HTTP): the response text holds a
     `http://127.0.0.1:8000/s/<token>/files/pilot/<name>.html` URL. `curl -i`
     on it returns `200`, `text/html`, the `Content-Security-Policy: sandbox`
     header, and a body with 60, 53.5 and 50. The same path under a forged
     token, or under another user's token, returns `404`.
   - **Server** (HTTP): a follow-up in the same session, "Serve that page from
     a web server on port 8050 and give me its link", yields a
     `.../s/<token>/ports/8050/` URL that returns `200` with the page.
   - **Isolation**: `u-code-2` asking "list the files in your sandbox folder"
     sees none of `u-code-1`'s files.

### Case: browser use

Use this when a change touches the browser tools, the daemon, the relay, the
live view or the browser image. Pilot searches public pages, so no sign-in is
needed. Use a fresh user, so the case also covers starting the browser.

1. Ask for a docs search and a summary:

   ```bash
   curl -s -X POST http://127.0.0.1:8000/api/v1/hosts/guide/request \
     -H 'Content-Type: application/json' -d '{"session_id":"s-web-1","user_id":"u-web-1",
     "message":"Search the Mash docs site for \"sandbox\" and summarize what the pages you find say. Cite their URLs."}'
   ```

   To watch it, run `mash browser view u-web-1` in the host container while
   the request runs and open the link it prints.

2. Verify, with criteria fixed before running:
   - **Tools** (event log): `browser_navigate` to `https://imsid.github.io/mashpy/`,
     then typing into the search box (`browser_type`, `browser_fill_form` or
     `browser_press_key`), then `browser_snapshot` or a click on a result.
     There are no `run_code` calls, and the last lifecycle event is
     `invoke_agent.end` with `status` `ok`.
   - **Browser** (CLI): `mash browser ls` shows a running browser for
     `u-web-1` and none for users that have not browsed.
   - **Answer**: it cites `https://imsid.github.io/mashpy/...` URLs that
     return `200` with `curl`, and what it says about them is on those pages.
   - **GitHub**: in the same session, "Search the GitHub issues of
     imsid/mashpy for \"browser\" and summarize the open ones." gets
     answered with issue or pull request numbers that
     `gh issue view <n> -R imsid/mashpy` (or `gh pr view`) confirms.
   - **Sites**: "Open https://example.com and tell me its title." gets a
     tool error saying the origin is outside the sites the agent may open,
     and no tool result in the event log holds that page's text.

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

```bash
KEY=$(grep -E '^MASH_API_KEY=' .env | cut -d= -f2- | tr -d '"')
api() { curl -s -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' "$@"; }
H=http://127.0.0.1:8000/api/v1
api -X PUT $H/policies/p-queue -d '{"sandbox": true}'
# post <session> <event> <message>
post() { api -X POST $H/sessions/$1/events -d "{\"event_id\":\"$2\",\"host_id\":\"guide\",\"app_id\":\"app-queue\",\"policy_id\":\"p-queue\",\"message\":\"$3\"}"; }
SLEEP='Builder: use run_code to run the shell command `sleep 40` in your sandbox (timeout 90). When it finishes, reply with exactly: timer done'
psql ... -c "select event_id,status,request_id,started_at,closed_at from events where session_id='s-q-1' order by seq"
psql ... -c "select request_id,agent_id,status,started_by,parent_request_id,recoveries from runtime_request where session_id='s-q-1' order by started_at"
```

1. **Queue** (API, tables): `post s-q-1 e-1 "$SLEEP"`, then at once
   `post s-q-1 e-2 'Builder: reply with exactly: second'`. Check:
   - both posts return `202`; e-2's body has `status` `queued` and a
     `request_id` already (derived from the session and event ids);
   - `GET $H/sessions/s-q-1/events/e-2` stays `queued` while e-1 is
     `running`, and e-2's `started_at` is not before e-1's `closed_at`;
   - each event has two `runtime_request` rows: the companion's
     (`started_by=user`) and the routed `builder` request
     (`started_by=companion`, `parent_request_id` = the companion's);
   - posting e-1 again returns `200` with the stored row, and no new
     `runtime_request` row appears.
2. **Stream** (API): `curl -N` e-2's
   `.../events/e-2/stream` while it is queued. The first frame is
   `event.queued`; then frames with `id:` lines, the companion's first and
   the routed request's after them with ids numbered on, ending at
   `request.completed`. Reconnecting with `?after=<an id in the middle>`
   returns only the frames after it and the same terminal frame.
3. **Cancel** (API, tables): in a fresh session, post a `$SLEEP` event
   and a second event behind it. Cancel the queued one with
   `POST $H/sessions/<s>/events/<e>/cancel`: it is `cancelled` with no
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
   `docker compose -f docker-compose.pilot.yml exec -it -w /tmp -e HOME=/tmp pilot pilot repl --host guide --app-id app-queue --policy-id p-queue --session-id <fresh>`.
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
(`docker logs mash-sandbox-<key>`), the browser's
(`docker logs mash-browser-<key>`, which holds Chromium's and Playwright MCP's
output too), and where
relevant the installed dependency itself, which is importable in the container:

```bash
docker compose -f docker-compose.pilot.yml exec -T pilot python -c \
  "import inspect; from dbos import DBOS; print(inspect.getsource(DBOS.resume_workflow_async))"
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
