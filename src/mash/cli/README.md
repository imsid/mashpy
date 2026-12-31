# CLI

`src/mash/cli` contains the `mash` command line, the REPL, and terminal rendering.

## Ship your own client

An app wraps the same command line with its own name and defaults:

```python
from mash.cli import App

app = App(
    name="fudge",
    default_base_url="http://127.0.0.1:8001",
    env_prefix="FUDGE",
    default_app="fudge",
    default_policy="fudge",
)

def main() -> int:
    return app.main()
```

Register `fudge = "fudge.cli:main"` in `[project.scripts]`. Running `fudge`
opens the REPL; `fudge run "hello"`, `fudge repl --continue`, `fudge workflow
run export`, `fudge sessions` and `fudge status` use the same connection.
The policy must already exist on the deployment. Messages go to whatever host
the URL points at.

Flags override environment variables. `env_prefix="FUDGE"` reads
`FUDGE_API_BASE_URL`, `FUDGE_API_KEY`, `FUDGE_APP_ID` and `FUDGE_POLICY_ID`
before their `MASH_` equivalents. The app's default URL comes next, then the
saved connection. A saved key, app and policy apply only when the saved URL
matches the resolved URL. The app and policy fall back to `default_app` and
`default_policy`, each a string or a callable. `connect` validates and saves
the resolved connection, app and policy.

`commands` takes extra `Command` objects; a handler receives `CLIContext`
and a list of arguments, and may be synchronous or async. The line shown for a
tool call, in the live row, the printed output and an approval, is the
preview the engine stamps on the call: the tool's own `preview(args)`, or
its name and first two arguments (`mash.tools.preview`). `workflow_renderers` maps workflow ids to result callbacks.
`theme` overrides the shared palette (`accent`, `agent`, `ok`, `error`,
`warn`, `muted`, `info`) in Rich output and the live input area. By default
the CLI prints in the terminal's own color, with only bold and italic. `name` also
sets the header and history file under `~/.mash/history/`.

`new_session` makes the id of every session the CLI starts: `repl` without a
session flag (or with `--continue`/`--resume` when there is none to go on
in), `/new`, and `run` without a session. It takes no arguments and returns
the id; the default is a random UUID. An app that keeps its own record of
sessions writes it here, before the session's first message. It runs on the
REPL's thread, so keep it quick. If it raises, no session starts: `repl` and
`run` exit with the error, and `/new` prints it and stays in the current
session. `--session-id` names a session the app already has, so it is not
called for one.

`list_sessions` returns the ids of the sessions the CLI may list:
`--continue`, `--resume`, `/resume`, `run --continue` and `sessions`. The
host keeps the ones it has and orders them by last activity, through
`POST /api/v1/agent/{agent_id}/sessions/lookup`. Without it the CLI lists all
of the app's sessions. An app whose users share an app id returns the
current user's sessions, so each sees only their own. It runs on the REPL's
thread too. If it raises, `repl` and `run` exit with the error and
`/resume` prints it.

An app for people outside a Mash project, such as a company's visitors, sets
three more fields:

```python
App(
    name="ask-exa",
    env_prefix="ASK_EXA",
    default_base_url="https://api.example.com/cli/exa.ai",
    default_api_key="pk_...",
    default_app="exa.ai",
    default_policy="public",
    mash_env=False,
    builtin_commands=("run", "new", "resume", "copy", "retry"),
)
```

- `default_api_key` is the key when no flag, variable or saved connection
  gives one. It is sent only to `default_base_url`. Everyone who has the app
  has it, so it must be safe to publish.
- `mash_env=False` reads neither the `MASH_` variables nor the nearest `.env`,
  so a Mash developer's own key never goes to the app's deployment. The app's
  own `env_prefix` variables still count.
- `builtin_commands` names the built-in commands to keep, on the command line
  and in the REPL. `repl`, `/help` and `/exit` always stay. A name left out is
  free for one of the app's own `commands`.

An async command handler can send a message as if the user had typed it, with
metadata for the deployment: `await ctx.send("Book a demo",
metadata={"command": "demo"})`. It is shown, answered, queued behind a running
request and retried like any other message.

Apps omit `host`, `agent`, `policy`, `sandbox` and `browser` operator
commands unless `operator_commands=True`. The built-in `mash` command is
`App(name="mash", operator_commands=True)` and prints help when invoked
without a command.

## Top-Level Commands

Global

- `--version`: print the installed Mash version and docs URL.
- Every command first loads the nearest `.env` from the working directory up, without overriding variables already set. `agent serve` is the exception: an agent process takes its environment from the host, which leaves out `MASH_HOST_SECRET` and `MASH_API_KEY`. The library itself never reads `.env`.

Connection bootstrap

- `connect --api-base-url URL [--api-key KEY] [--app-id ID] [--policy-id ID]`: validate and persist the deployment connection used by the other commands. `connect` checks `GET /health` before saving, so a wrong URL or key fails here. `--app-id` and `--policy-id` save the app that REPL messages and `/workflow run` act for and the policy they run under; every event needs both. The deployment is one host, so there is nothing else to target.

Common options shared by most host-facing commands

- `--api-base-url URL`
- `--api-key KEY`
- `--app-id ID`, `--policy-id ID`: the app to act for and the policy to run under, over the saved connection's
- `--agent ID` on `sessions` and `history`: the agent whose sessions to read (the companion on a host)
- If these are omitted, the CLI resolves them from env (`MASH_API_BASE_URL`, `MASH_API_KEY`) or saved config from `mash connect`.

Host-facing commands

- `status [common]`: show the deployment base URL, the agent count, and the agents and workflows the companion routes to.
- `browse [common]`: the agents the companion routes to, with their descriptions, and its workflows with their steps.
- `agents [common]`: list every agent on the host, built-in ones included, and their display names.
- `workflows [common]`: list the deployment's workflows with step count and step kinds.
- `sessions [common]`: list sessions for the target agent.
- `history [common] --session-id ID [--limit N]`: show a session's turns, the last N with `--limit`. On a host these are the conversation's board entries, whichever agent wrote them; with `--agent ID`, that agent's own turns.
- `repl [common] [--session-id ID | --continue | --resume] [--debug]`: start the REPL on the host, for the resolved app and policy. Each message is an event in the REPL's session. Without a session flag it starts a new session. `--continue` goes on in the app's most recent session, `--resume` opens a picker of the app's sessions (first message, turns, time since last activity), and `--session-id` names one. A resumed session prints as it ran: every message replays its event's stream, so routes, tool calls, questions with the answers they got, and answers show as they did live. A message still running in it is followed live, and queued ones wait behind it. `--debug` starts it at the detail level, which Ctrl-O also switches. It needs an app and a policy from the flags or `mash connect`. `repl` and `run` take no `--agent`: to talk to one agent, deploy a host with that agent.
- `run [common] [MESSAGE] [--session-id ID | --continue] [--json]`: post one event, print its answer and exit. The message is the argument, or stdin when there is none (`git diff | mash run`). The answer goes to stdout as the agent wrote it. Tool and subagent lines go to stderr when stderr is a terminal, so a pipe gets the answer alone. `--json` prints each stream event as one JSON object per line. A message that starts with `@agent` goes to that agent, as in the REPL. Without a session flag the event starts a new session. The exit status is 0 when the request completed, 1 when it failed, 2 when it asked for input (an approval, a question, a browser handoff), in which case it is cancelled, and 130 on Ctrl-C, which also cancels it.
- `workflow list [common]`: list the workflows the target can run.
- `workflow run [common] WORKFLOW_ID [--input JSON | --input @FILE] [--dedup-key KEY] [--attempts N] [--no-follow]`: start a run for the connection's app and policy and follow its steps to the result. `--no-follow` prints the run id and exits. `--attempts` is how many tries each step gets (1 to 5). A workflow of code steps runs without an app or a policy.
- `workflow schedule [common] WORKFLOW_ID --cron "MIN HOUR DAY MONTH WEEKDAY" [--for DURATION] [--now] [--dedup-key KEY] [--input JSON | --input @FILE] [--attempts N]`: run the workflow at the times of a cron expression, read in UTC. `--for` ends the schedule after `DURATION` (seconds or `30s`, `10m`, `2h`, `7d`); a cron that fires more than once an hour needs it, at most `24h`. `--now` starts the first run at once. The workflow's last step must output `done`, `notify` or both. A schedule made here has no conversation to report to; `workflow schedules` and `workflow status` show it.
- `workflow schedules [common]`: list the host's schedules: status, cron, next run and how many runs.
- `workflow status [common] SCHEDULE_ID | WORKFLOW_ID RUN_ID`: show a schedule with its newest runs and last output, or a run's status, schedule, steps and output.
- `workflow edit [common] SCHEDULE_ID [--cron "MIN HOUR DAY MONTH WEEKDAY"] [--for DURATION | --no-end] [--input JSON | --input @FILE] [--attempts N]`: change only what the flags name. `--for` ends the schedule `DURATION` from now; `--no-end` lets it run until cancelled. `--input` replaces the whole input, and the next run starts from it. A paused schedule stays paused.
- `workflow pause [common] SCHEDULE_ID`: pause a schedule; a run in flight finishes.
- `workflow resume [common] SCHEDULE_ID | WORKFLOW_ID RUN_ID`: resume a paused schedule from its next cron time, or a failed or cancelled one-off run from its failed step.
- `workflow cancel [common] SCHEDULE_ID | WORKFLOW_ID RUN_ID`: end a schedule for good, or cancel a run. A queued run ends at once; a running one stops at its next step.
- The `workflow` commands exit 1 when the command or a step fails.

Policies (operator command)

- `policy put ID --file FILE`: create the policy, or replace the whole of an existing one, from a JSON object (`--file -` reads stdin), and print it.
- `policy get ID`: print the policy.
- `policy rm ID`: delete the policy with its sandbox and browser profile. Refused while a session on it has a queued or running event.

Host management

- `host serve [options]`: run the Mash host API server.
- `--host-app module:attribute` or `MASH_HOST_APP`: host target to load.
- `--host`: API bind host. Defaults to `127.0.0.1` or `MASH_API_HOST`.
- `--port`: API bind port. Defaults to `8000` or `MASH_API_PORT` / `PORT`.
- `--api-key`: bearer API key, or `MASH_API_KEY`. Required unless `--host` is a loopback address; without one `host serve` exits.
- `--cors-origin`: repeatable allowed CORS origin.
- `--disable-observability`: disable telemetry endpoints.
- `MASH_HOST_SECRET`: derives each agent's, each sandbox's and each browser's token and enables the `/h2a`, `/sandbox` and `/browser` relays.
- The host runs `agent serve` once per agent as a child process. With a reachable Docker daemon it starts sandboxes for the agents' code, and browsers when an agent's spec lists `browser_sites()`; it logs which it chose, and the images.

Agent processes

- `agent serve --agent ID [options]`: serve one agent of the host behind its own `AgentServer`. The host runs this for every agent; you rarely run it by hand. The host is built, under `MASH_HOST_ID`, but not started; the companion's routed requests and workflow runs go to the host's `/h2a` relay.
- `--host-app module:attribute` or `MASH_HOST_APP`: the same host target the host runs.
- `--host`: bind host. Defaults to `127.0.0.1` or `MASH_AGENT_BIND_HOST`.
- `--port`: bind port. Defaults to `9000` or `MASH_AGENT_PORT`.
- `--reuse-port`: bind with `SO_REUSEPORT`, beside the socket the host holds the port with.
- `MASH_AGENT_TOKEN` (required): the agent's token. Every route but `/health` requires it.
- `MASH_HOST_API_URL` (required): the host's base URL, for the companion's calls and the sandbox tools.
- `MASH_HOST_ID`: the serving host's id, so this process builds the host under it and stamps it on what it writes.
- `MASH_SANDBOX_ENABLED=1`: the host has sandboxes, so the agent gets `run_code` and `edit_file`, and `sandbox_put` and `sandbox_get` when its spec declares file roots.
- `MASH_BROWSER_ENABLED=1`: the host has browsers, so the agent gets the browser tools when its spec lists sites.
- `MASH_PARENT_PID`: the process shuts down when this pid's process exits.
- On start the process continues this agent's requests that are `running`, from their checkpoints. Idle, it makes no database queries and its connection pool closes idle connections.

Sandboxes

- `sandbox serve [--host H] [--port 9000] [--workspaces DIR]`: the sandbox daemon, run inside each sandbox container. Requires `MASH_SANDBOX_TOKEN`.

Sandbox administration (through the host's `/api/v1/sandboxes`, so with any sandbox provider; the connection comes from `--api-base-url` and `--api-key`, before or after the subcommand, then the environment, then `connect`)

- `sandbox ls`: list sandboxes with policy, status, uptime, the calls in flight, and the provider's name for each.
- `sandbox shell <policy_id> (--agent ID | --root)`: a shell in the policy's sandbox, started if it is stopped, as that agent's uid in its folder or as root in `/home/agent/workspaces`. Needs a terminal and a host with `MASH_SANDBOX_SHELL=1`. An agent that has not used the sandbox yet has no uid, and the command says so. The command exits with the shell's exit status. History is appended to `/home/agent/workspaces/.admin_history`; admin commands are not in the event log.
- `sandbox stop <policy_id>`: stop the sandbox now, unless a call is in flight. Its files are kept, and the policy's next call or link starts it again.

Browsers

- `browser serve [--host H] [--port 9000] [--home DIR] [--novnc-dir DIR]`: the browser daemon, run inside each browser container. It starts Xvfb, Chromium, x11vnc and Playwright MCP as its children and restarts any that exits. `--cdp-url` and `--mcp-url` use a Chromium and a Playwright MCP that are already running instead. Requires `MASH_BROWSER_TOKEN`.

Browser administration (run on the Docker host; browsers are found by the `mash.browser.policy` label; `--namespace` as for sandboxes)

- `browser ls [--namespace NS]`: list browsers with policy, status, uptime, and container name (the volume has the same name).
- `browser view <policy_id> [--public-url URL]`: print a live-view link to the policy's browser, valid for 15 minutes. Needs `MASH_HOST_SECRET` and `MASH_PUBLIC_URL` (or `--public-url`), the address users reach the host at.
- `browser stop <policy_id> [--namespace NS]`: stop the browser now. Its profile is kept, and the policy's next browser call starts it again.

Notes

- If no command is given, the CLI prints help.
- Every message goes to a host. Its companion picks the agent or workflow, and the REPL follows that agent's reply on the same event stream.

## Workflow reports

On a host the REPL follows the session's new events (`GET
/api/v1/events/stream?session_id=…`). When a run or schedule of the
conversation ends and posts its exit event, the workflow manager's report on
it shows like a reply: a `● Workflow '…' run … ended: …` line, a live row
while the report is written, then the report. It takes the foreground only
when nothing else is there: a report that comes while an answer streams
queues behind it, and a message you send while a report is written queues
behind the report. Ctrl-C cancels a report as it does any request.

The status bar shows `N workflow(s) running` and `N schedule(s) active` for
the conversation. They are read when the REPL starts or changes session,
when a report comes, after the workflow manager's turn and after a
`/workflow` command; nothing polls.

## REPL Commands

`/help` lists the commands under four headings. `/` in the input opens the
same list as a menu, filtered as you type, and a command's arguments are
offered after its name.

Session

- `/new`: start a new session, its id made by the app's `new_session`, without leaving the REPL. The screen and its scrollback are cleared.
- `/resume`: open the session picker (the sessions other than this one) and go on in the one you choose. The screen and its scrollback are cleared and the session replays as it ran, as `--resume` does at start. Neither works while a request runs in the foreground.
- `/compact`: summarize the conversation's board so far. Later requests start from the summary.
- `/board`: the conversation's board: its size against the companion's threshold, the headroom before the next summary, the last summary (entry, when, entries covered, auto or manual, size) and the share each author filled. `/board entries` lists the entries since the last summary, one line each with the tokens it added and the board's size after it; `/board entries all` lists every entry; `/board <n>` prints entry `n` in full.
- `/usage`: the tokens the session used, one row per agent with its model, runs, input, output and cache tokens. On a host the companion's row comes first and each agent it routed to (`↳`) follows; a totals row closes the table.
- `/copy`: copy the last answer to the system clipboard. `/copy code` copies its last code block. Where there is no system clipboard, Ctrl-Y pastes the text into the input.

Requests

- `/retry`: send the last message again as a new event and follow it.
- `/trace [N]`: where the time and tokens of the N most recent messages went (default 1). For each message, a table of every request it took, the companion's and each agent's, with time, steps, tool calls, and input, cached and output tokens; input counts cached tokens. Then the timing breakdown, tool stats and slowest operations of each agent that worked on it, or of the companion when it answered alone.

Deployment

- `/agents`: the agents the REPL's requests can reach, each with its display name, description, capabilities and usage guidance. These are the host's agents, which the companion routes to. When the companion can't tell which one a message is for, it asks you to pick one.
- `/tools`: the tools and skills of those agents.
- `/workflow` or `/workflow list`: list registered workflows (host-attached only when connected through a host).
- `/workflow run <workflow_id> [dedup_key] [--attempts N] [--no-follow] [--input JSON_OBJECT]`: start a workflow run for the REPL's app and policy and follow its steps. `--no-follow` prints the run id and returns. A run the REPL doesn't follow reports back to this conversation: its exit event lands in the session, and the companion answers it.
- `/workflow schedule <workflow_id> --cron MIN HOUR DAY MONTH WEEKDAY [--for 2h] [--now] [--key KEY] [--attempts N] [--input JSON_OBJECT]`: schedule the workflow at the times of the cron, in UTC. `--cron` takes the next five words, or one quoted string. The schedule reports to this conversation: a run that says `notify` or fails, and the schedule's end.
- `/workflow schedules`: every schedule on the host, newest first.
- `/workflow runs`: this conversation's schedules and runs, newest first.
- `/workflow status <schedule_id>` or `/workflow status <workflow_id> <run_id>`: show a schedule with its newest runs, or a run's status, schedule, steps and output. Any run id works, a composed run's too.
- `/workflow edit <schedule_id> [--cron MIN HOUR DAY MONTH WEEKDAY] [--for 2h | --no-end] [--attempts N] [--input JSON_OBJECT]`: change a schedule's cron, end, attempts or input and show it. Only the flags given change. `--input` replaces the whole input; `/workflow status` shows the current one.
- `/workflow pause <schedule_id>`: pause a schedule.
- `/workflow resume <schedule_id>` or `/workflow resume <workflow_id> <run_id>`: resume a paused schedule, or a failed or cancelled one-off run from its failed step.
- `/workflow cancel <schedule_id>` or `/workflow cancel <workflow_id> <run_id>`: end a schedule, or cancel a run; a running one stops at its next step.
- `/memory`: the app's Cortex profile and entries. `/memory add <text>` pins a fact (`topic: fact` names its topic) and `/memory forget <id>` removes an entry. On a deployment without Cortex it says so.
- `/browser`: the sites the policy's browser is signed in to. `/browser forget <site>` signs out of one.

REPL

- `/help`, `/keys`: the commands, and the keys.
- `/feedback <message>`: record a free-form note or bug report about the current session. The message is stored with the host, agent, session, and last request id so app developers can read it back later through the feedback API.
- `/clear`: clear the screen.
- `/exit`: leave the REPL.

A command registered by an app is listed under the `group` it names, or
under More.

### While a request runs

The input stays open while a request runs. `prompt_toolkit` draws everything
below the last finished line: the rows of the running request, the input box
(the input between two rules, as tall as its text), and under it the status
bar, or the open `/` or `@` menu in its place. Finished output is printed
above them with `rich` and scrolls up like any other terminal output, so once
the screen has filled the box stays on its last rows. A question asked during
a request (approval, choice, a typed answer) gets the same rules.

- The live row shows the running request: its phase or current tool, elapsed
  time and tokens. Queued messages are listed below.
- Each finished tool call prints one line, such as `✓ search(q=x) 2.5s`.
- The answer prints as markdown, one finished block at a time while it
  streams, and once in total. The block still being written is drawn above
  the live rows as it will print, and moves into the scrollback in place
  when it is done.
- A message is printed under the `›` mark when it is sent: a queued message
  when its turn comes.
- A message sent while a request runs is posted at once as an event, waits
  in the session's queue on the host, and is shown as queued until it starts.
  Up on an empty input takes the last queued message back for editing and
  cancels its event; sending it again posts a new one.
- Ctrl-C clears the input when it has text. With an empty input it cancels
  the running request. At an idle prompt, a second Ctrl-C within two seconds
  leaves the REPL, as does Ctrl-D. Esc also cancels the running request.
  Cancelling cancels its event, and with it the request the companion routed
  the message to.
- Ctrl-O switches between the default level and the detail level. The detail
  level adds a line per model step (action, tokens, time), tool results, and
  a totals line when a request ends.
- Ctrl-L clears the screen.
- The status bar shows the host, the session's input, output and cached input
  tokens (`58k in · 3.8k out · 30k cached`, the requests the companion routed
  included), and the keys that apply. The counts are each provider's own:
  Anthropic's input leaves cached input out, OpenAI's and Gemini's count it.

When stdin is a pipe or a file, the REPL reads one message or command per
line and runs each to its end before reading the next. Nothing is live in
that mode, and a request that asks an interaction is cancelled, since nobody
is there to answer.

Leaving the REPL while a request runs does not cancel it. The REPL prints
`[a1b2c3d4] is still running on the host.`

When a request waits on an interaction, the REPL asks for the answer in place
and puts the draft you were typing back afterwards. The question is printed,
then a menu opens under it (`ask.py`):

- An approval lists Approve, Deny and Skip. The tool call it is about is
  shown under the question, and `View the full call` prints all of its
  arguments.
- A choice lists the options as checkboxes. Space checks options and Enter
  answers with the checked ones, or with the highlighted one when none is
  checked.
- A `browser` handoff asks the host for a live-view link
  (`POST .../events/{event_id}/interactions/{interaction_id}/handoff`), prints
  it, opens it in your browser, and lists Done and Cancel.
- Any other question takes a line of text.

Up, Down, a number or an option's first letter move through a menu, and Enter
answers. Ctrl-C at a question cancels the request that asked. Ctrl-D leaves
the REPL. The companion's own questions (pick an agent, a workflow input it
could not fill) and the routed agent's questions come the same way. When
several are waiting, the question says
how many more there are. A question whose interaction is answered somewhere
else, times out, or belongs to a request that ended closes by itself.

### Input

The input line is a `prompt_toolkit` session (`input.py`). Its editing comes
from the library:

- Enter sends the message. Alt+Enter, Ctrl-J, or `\` then Enter add a line.
- Up and Down move between the lines of a message. On the first or last line
  they step through history, and the unsent draft comes back on the way down.
- Shift+arrows, Shift+Home and Shift+End select. Typing replaces the
  selection and Backspace deletes it.
- Ctrl-W cuts the previous word or the selection, Ctrl-K and Ctrl-U cut to the
  end and start of the line, and Ctrl-Y pastes. Cut text also goes to the
  system clipboard through `pyperclip`; where it finds no clipboard mechanism
  the cut text stays available inside the input.
- Ctrl-_ undoes. Ctrl-X Ctrl-E opens the draft in `$EDITOR`.
- A paste never sends the message. A paste of more than 20 lines shows as
  `[pasted 84 lines #1]` and is sent in full.
- `/` opens the command menu with each command's description, filtered as you
  type.
- `@` at the start of a message opens the menu of the host's agents.
  `@pilot fly it` sends `fly it` to `pilot` with no companion model call; the
  next message goes through the companion as usual. A name that is not one of the
  host's agents is refused before anything is posted.
- History is kept per app in `~/.mash/history/`.

Shift+Enter is the same key as Enter in most terminals, so it sends. A mouse
selection belongs to the terminal: it copies output, and Delete does not erase
it in the input. Shift+Up/Down and Option-as-Meta depend on terminal settings.

Each `/command` invocation is wrapped in `command.start` and
`command.complete`/`command.error` events. The REPL ships them
best-effort to the deployment (`POST /telemetry/command-events`), where they land
in the agent's runtime event log and surface in the admin UI's CLI logs. Shipping
runs on a background thread and never blocks or breaks the session if the host is
slow or unreachable.

## Main Components
- `app.py`: `App`, the top-level parser, command dispatch, and command execution. `__main__.py` runs it with `python -m mash.cli`.
- `oneshot.py`: `mash run`: one event, its answer on stdout, an exit status.
- `client.py`: HTTP client used to talk to hosted Mash agents.
- `session.py`: the REPL loop. It owns the input, posts each message as an event, follows the running event's stream as an asyncio task, shows the queued ones, and asks interactions.
- `views.py`: the state of one request and `reduce`, which applies a stream event to it and returns the output that event finished. It prints nothing.
- `render.py`: the theme, the lines printed for finished output, and the live rows and status bar.
- `ask.py`: the menu that answers an interaction and picks a session.
- `sessions.py`: the session picker's rows.
- `input.py`: the input line: the `prompt_toolkit` session, the Enter and paste bindings, the `/` and `@` menus, and the clipboard.
- `mention.py`: `@agent message`: the agent a message names, checked against the host's agents.
- `commands.py` and `slash/`: command context, registration, and built-in commands grouped by purpose. A handler may be a plain function, which runs on a thread, or a coroutine function.
- `config.py`: saved connection config.

## Public Exports
- `App`
- `MashHostClient`, `MashHostClientError`
- `Repl`, `Target`
- `CLIContext`
- `Command`, `CommandRegistry`
