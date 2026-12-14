---
title: Building an Agent CLI
description: Ship a branded terminal client with mash.cli.App.
date: 2026-06-08
author: imsid
tags:
  - guide
  - cli
---

# Building an Agent CLI

A Mash app ships its own client by configuring `App`. It uses the same live
REPL, request streaming, session picker and one-shot commands as `mash`.
Deploy your host first, and create the policy its events run under with
`mash policy put my-app --file policy.json`.

## Define the client

```python
# my_app/cli.py
import getpass
from mash.cli import App, Command


def hello(ctx, args):
    ctx.renderer.info(f"Hello from {ctx.app_id}!")


app = App(
    name="my-app",
    default_base_url="http://127.0.0.1:8000",
    env_prefix="MY_APP",
    default_app="my-app",
    default_policy=lambda: f"my-app-{getpass.getuser()}",
    commands=[Command(name="hello", help="Say hello", handler=hello, group="App")],
    theme={"accent": "green"},
)


def main() -> int:
    return app.main()
```

Every message is an event posted to the host, and every event names an app
and a policy. Here each operating-system user gets a policy of their own, so
each has their own sandbox and browser profile. The client talks to whatever
host the URL points at; which agents it routes to is decided by that host's
deploy.

Register the executable in `pyproject.toml`:

```toml
[project.scripts]
my-app = "my_app.cli:main"
```

Install the project, then run:

```bash
my-app
my-app repl --continue
my-app repl --resume
my-app run "summarize yesterday's errors"
my-app workflow run export --input '{"table": "bills"}'
my-app status
```

## Connection, app and policy

Flags override environment variables. `MY_APP_API_BASE_URL`, `MY_APP_API_KEY`,
`MY_APP_APP_ID` and `MY_APP_POLICY_ID` take precedence over the corresponding
`MASH_` variables. The default URL is used next, then the connection saved by
`connect`. A saved key, app and policy are used only for the same deployment
URL. The app and policy fall back to `default_app` and `default_policy`, each
a string or a callable. The policy must already exist on the deployment.

```bash
my-app connect --app-id my-app --policy-id my-app-sam
my-app repl --policy-id my-app-sam
```

The app name appears in its header and names its history file under
`~/.mash/history/`. Operator commands are omitted unless the app sets
`operator_commands=True`.

## Sessions the app records

The CLI makes up the id of each session it starts: `repl` without a session,
`/new`, and `run` without a session. An app that keeps its own record of
sessions, such as which of its users started each one, passes `new_session`,
and the CLI calls it for every one of those ids:

```python
def new_session() -> str:
    session_id = f"my-app:{uuid4()}"
    db.insert_session(session_id, user=current_user())
    return session_id

app = App(name="my-app", new_session=new_session)
```

The row exists before the session's first message. If `new_session` raises,
no session starts: `repl` and `run` exit with the error, and `/new` prints it
and stays in the session it was in. A client that posts to the API directly
needs none of this: it names each session's id itself.

The same record decides what the user can go back to. Without more, the
CLI lists every session of the app, so users who share an app id see each
other's sessions in `--resume` and `/resume`. `list_sessions` returns the ids
the current user may open:

```python
app = App(
    name="my-app",
    new_session=new_session,
    list_sessions=lambda: db.session_ids_for(current_user()),
)
```

`--continue`, `--resume`, `/resume`, `run --continue` and `sessions` list
only those. The app says which sessions; the host keeps the ones it has and
orders them by last activity, with each one's first message and turns for
the picker.

## Extend the REPL

A `Command` handler receives the current `CLIContext` and parsed argument
list. It may be an async function; synchronous handlers run in a worker
thread so input and streaming stay responsive. Use `ctx.renderer` for output.
Commands appear in `/help` and slash completion, grouped by `Command.group`.

The line shown for a tool call, while it runs, when it finishes and in an
approval, is the preview the tool gives with `preview(args)`, or its name and
first two arguments. The host sends it with the call, so every client shows
the same line. `theme` applies to Rich and
prompt_toolkit. `workflow_renderers={"export": render_export}` supplies a
callback for that workflow's result, in the REPL and top-level workflow
commands.

For the complete command and customization reference, see the
[CLI README](https://github.com/imsid/mashpy/blob/main/src/mash/cli/README.md).
