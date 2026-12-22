"""``App``: a client for one Mash app, built from the ``mash`` command line.

An app that runs on Mash ships its own command with a few lines::

    from mash.cli import App

    app = App(name="fudge", env_prefix="FUDGE")

    def main() -> int:
        return app.main()

``mash`` itself is ``App(name="mash", operator_commands=True)``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Collection, Mapping, Sequence

from dotenv import find_dotenv, load_dotenv

from mash import __version__, get_docs_url
from mash.agents.companion import COMPANION_AGENT_ID
from mash.api.main import add_agent_serve_parser, add_serve_parser
from mash.cli.browser import add_browser_parser
from mash.cli.sandbox import add_sandbox_parser

from .ask import menu
from .board import read_entries
from .client import MashHostClient
from .commands import Command
from .config import CLIConfig, load_config, save_config
from .oneshot import read_message, run_once
from .render import RichRenderer
from .session import Repl, Target, new_session_id
from .sessions import PICKER_HINT, PICKER_LIMIT, session_options, session_title


@dataclass(frozen=True)
class App:
    """What one app's client is called, where it connects and how it looks."""

    # The program name, the REPL's header line and the input history file.
    name: str
    description: str = ""
    # The deployment when no flag or environment variable names one.
    default_base_url: str | None = None
    # "FUDGE" reads FUDGE_API_BASE_URL, FUDGE_API_KEY, FUDGE_APP_ID and
    # FUDGE_POLICY_ID before the MASH_ ones.
    env_prefix: str | None = None
    # The API key when no flag, variable or saved connection gives one. It is
    # sent only to ``default_base_url``. Whoever has the app has it, so it must
    # be a key that is safe to publish.
    default_api_key: str | None = None
    # False for an app people run outside a Mash project: it reads neither the
    # MASH_ variables nor the nearest .env, so a Mash developer's own key is
    # never sent to the app's deployment.
    mash_env: bool = True
    # The app and the policy when no flag, variable or saved connection names
    # one: requests and workflow runs act for the app under the policy.
    default_app: str | Callable[[], str] | None = None
    default_policy: str | Callable[[], str] | None = None
    # Style names to colors, over ``render.DEFAULT_THEME``.
    theme: Mapping[str, str] | None = None
    # Slash commands added to the REPL's own.
    commands: Sequence[Command] = ()
    # The built-in commands to keep, by name, on the command line ("run") and
    # in the REPL ("new"); None keeps them all. ``repl``, ``/help`` and
    # ``/exit`` always stay.
    builtin_commands: Collection[str] | None = None
    # Workflow id -> (result) -> None, which prints that workflow's result.
    workflow_renderers: Mapping[str, Callable[[dict[str, Any]], None]] | None = None
    # () -> the id of each session the CLI starts: the REPL without a
    # session, /new, and run without a session. The app may record the
    # session before its first message; if it raises, no session starts.
    new_session: Callable[[], str] = new_session_id
    # () -> the ids of the sessions the CLI may list: --continue, --resume,
    # /resume, run --continue and sessions. The host orders them by last
    # activity. None lists all of the app's sessions.
    list_sessions: Callable[[], Sequence[str]] | None = None
    # host serve, agent serve, policy, sandbox and browser: for whoever runs
    # the deployment, not for its users.
    operator_commands: bool = False

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("an App needs a name")

    def env(self, name: str) -> str | None:
        """``<PREFIX>_<name>`` when the app has a prefix and it is set, else
        ``MASH_<name>`` when the app reads those."""
        prefixes = [self.env_prefix, "MASH" if self.mash_env else None]
        for prefix in filter(None, prefixes):
            value = os.environ.get(f"{prefix}_{name}", "").strip()
            if value:
                return value
        return None

    def app_id(self) -> str | None:
        """The app id requests act for by default."""
        return _resolved(self.default_app)

    def policy_id(self) -> str | None:
        """The policy requests run under by default."""
        return _resolved(self.default_policy)

    def keeps(self, command: str) -> bool:
        """Whether the app keeps this built-in command."""
        return self.builtin_commands is None or command in self.builtin_commands

    def session_ids(self) -> list[str] | None:
        """The sessions the app lets the CLI list, or None for all of them."""
        return None if self.list_sessions is None else list(self.list_sessions())

    def main(self, argv: Sequence[str] | None = None) -> int:
        """Run the app's command line; returns the exit status."""
        return main(argv, app=self)


def _resolved(value: str | Callable[[], str] | None) -> str | None:
    text = value() if callable(value) else value
    return (text or "").strip() or None

# Built-in commands an app can't leave out: without a subcommand it opens the
# REPL, and the REPL says how to use it and how to leave it.
ALWAYS_KEPT = frozenset({"repl", "help", "exit"})

# The `mash` command line: every command, and the saved connection alone.
MASH = App(name="mash", operator_commands=True)


def _print_help(parser: argparse.ArgumentParser) -> int:
    parser.print_help()
    return 0


def _connection(
    args: argparse.Namespace, app: App
) -> tuple[str, str | None, CLIConfig | None]:
    """The deployment's URL, its API key, and the saved connection when it applies.

    A flag wins over the environment, which wins over the app's default URL,
    which wins over the connection ``connect`` saved. The saved
    connection applies only when it was saved for the resolved URL, so a
    key saved for one deployment is never sent to another.
    """
    saved = load_config()
    base_url = (
        getattr(args, "api_base_url", None)
        or app.env("API_BASE_URL")
        or app.default_base_url
        or (saved.api_base_url if saved else "")
    ).strip()
    if (
        saved
        and saved.api_base_url.rstrip("/") != base_url.rstrip("/")
    ):
        saved = None
    api_key = (
        getattr(args, "api_key", None)
        or app.env("API_KEY")
        or (saved.api_key if saved else None)
        or (app.default_api_key if _is_default_url(app, base_url) else None)
    )
    return base_url, api_key, saved


def _is_default_url(app: App, base_url: str) -> bool:
    default = (app.default_base_url or "").strip().rstrip("/")
    return bool(default) and base_url.rstrip("/") == default


def _identity(
    args: argparse.Namespace, app: App, saved: CLIConfig | None
) -> tuple[str | None, str | None]:
    """The app and policy: a flag, then the environment, the saved connection, the App."""
    app_id = (
        getattr(args, "app_id", None)
        or app.env("APP_ID")
        or (saved.app_id if saved else None)
        or app.app_id()
    )
    policy_id = (
        getattr(args, "policy_id", None)
        or app.env("POLICY_ID")
        or (saved.policy_id if saved else None)
        or app.policy_id()
    )
    return app_id, policy_id


def _require_identity(app: App, app_id: str | None, policy_id: str | None) -> tuple[str, str]:
    if not app_id or not policy_id:
        raise ValueError(
            "an app id and a policy id are required. Use --app-id and --policy-id, "
            f"or `{app.name} connect --app-id <app> --policy-id <policy>`."
        )
    return app_id, policy_id


def _resolve_connection(
    args: argparse.Namespace, app: App
) -> tuple[str, str | None, str | None, str | None, str | None]:
    base_url, api_key, saved = _connection(args, app)
    agent_id = getattr(args, "agent", None)
    app_id, policy_id = _identity(args, app, saved)
    if not base_url:
        raise ValueError(
            f"API base URL is required. Use --api-base-url or `{app.name} connect`."
        )
    return base_url, api_key, agent_id, app_id, policy_id


def _build_repl(
    app: App, client: MashHostClient, target: Target, *, debug: bool = False
) -> Repl:
    """A REPL with the app's name, theme, commands and renderers."""
    repl = Repl(
        client,
        target,
        debug=debug,
        app_name=app.name,
        theme=app.theme,
        new_session=app.new_session,
        list_sessions=app.session_ids,
    )
    for command in repl.command_registry.list_commands():
        if command.name not in ALWAYS_KEPT and not app.keeps(command.name):
            repl.command_registry.unregister(command.name)
    for command in app.commands:
        repl.command_registry.register(command)
    for workflow_id, render in (app.workflow_renderers or {}).items():
        repl.register_workflow_result_renderer(workflow_id, render)
    return repl


def _run_workflow_command(
    client: MashHostClient, args: argparse.Namespace, target: Target, app: App
) -> int:
    """``mash workflow ...``: the REPL's ``/workflow`` command, run once.

    Returns 1 when the command printed an error.
    """
    words = [args.workflow_command]
    if args.workflow_command == "run":
        words.append(args.workflow_id)
        if args.dedup_key:
            words.append(args.dedup_key)
        if args.no_follow:
            words.append("--no-follow")
    elif args.workflow_command == "schedule":
        words.extend([args.workflow_id, "--cron", args.cron])
        if args.lifetime is not None:
            words.extend(["--for", args.lifetime])
        if args.now:
            words.append("--now")
        if args.dedup_key:
            words.extend(["--key", args.dedup_key])
    elif args.workflow_command == "edit":
        words.append(args.id)
        if args.cron is not None:
            words.extend(["--cron", args.cron])
        if args.lifetime is not None:
            words.extend(["--for", args.lifetime])
        if args.no_end:
            words.append("--no-end")
    elif args.workflow_command in ("status", "resume", "cancel", "pause"):
        words.append(args.id)
        if getattr(args, "run_id", None):
            words.append(args.run_id)
    if args.workflow_command in ("run", "schedule", "edit"):
        if args.attempts is not None:
            words.extend(["--attempts", str(args.attempts)])
        if args.input is not None:
            raw = args.input
            if raw.startswith("@"):
                with open(raw[1:], encoding="utf-8") as handle:
                    raw = handle.read()
            words.extend(["--input", raw.strip()])
    repl = _build_repl(app, client, target)
    repl.context.interactive = False
    failed = False
    report = repl.renderer.error

    def error(text: str) -> None:
        nonlocal failed
        failed = True
        report(text)

    repl.renderer.error = error  # type: ignore[method-assign]
    command = repl.command_registry.get("workflow")
    assert command is not None
    command.handler(repl.context, words)
    return 1 if failed else 0


def _resolve_saved_connection(
    args: argparse.Namespace,
    renderer: RichRenderer,
    app: App,
) -> tuple[str, str | None] | None:
    base_url, api_key, _ = _connection(args, app)
    if not base_url:
        renderer.error(
            f"API base URL is required. Use --api-base-url or `{app.name} connect`."
        )
        return None
    return base_url, api_key


def _agent_rows(agents: list[dict]) -> list[list[str]]:
    rows: list[list[str]] = []
    for agent in sorted(agents, key=lambda a: str(a.get("agent_id") or "")):
        metadata = agent.get("metadata") or {}
        if not isinstance(metadata, dict):
            metadata = {}
        rows.append(
            [
                str(agent.get("agent_id") or ""),
                str(metadata.get("display_name") or ""),
                str(metadata.get("description") or ""),
            ]
        )
    return rows


def _workflow_rows(workflows: list[dict]) -> list[list[str]]:
    rows: list[list[str]] = []
    for workflow in sorted(workflows, key=lambda w: str(w.get("workflow_id") or "")):
        rendered_steps = []
        for step in workflow.get("step_preview") or []:
            if isinstance(step, dict):
                rendered_steps.append(
                    f"{step.get('step_id') or ''} ({step.get('kind') or ''})"
                )
        rows.append([str(workflow.get("workflow_id") or ""), ", ".join(rendered_steps)])
    return rows


def _run_browse(client: MashHostClient, renderer: RichRenderer) -> int:
    host = client.get_host()
    renderer.info("Agents the companion routes to")
    renderer.table(["Agent", "Name", "Description"], _agent_rows(host.get("agents") or []))

    renderer.info("Workflows the companion routes to")
    members = set(host.get("workflows") or [])
    workflow_rows = _workflow_rows(
        [w for w in client.list_workflows() if w.get("workflow_id") in members]
    )
    if workflow_rows:
        renderer.table(["Workflow", "Steps"], workflow_rows)
    else:
        renderer.info("(none)")

    renderer.info("Talk to the host with `mash repl`.")
    return 0


def _run_connect(args: argparse.Namespace, app: App) -> int:
    renderer = RichRenderer(theme=app.theme)
    connection = _resolve_saved_connection(args, renderer, app)
    if connection is None:
        return 1
    base_url, api_key = connection

    # Validate the connection before saving so a wrong URL or key fails here,
    # not on the next command.
    client = MashHostClient(base_url, api_key=api_key)
    try:
        client.health()
    except Exception as exc:
        renderer.error(f"could not connect to {base_url}: {exc}")
        return 1
    finally:
        client.close()

    _, _, saved = _connection(args, app)
    app_id, policy_id = _identity(args, app, saved)
    path = save_config(
        CLIConfig(
            api_base_url=base_url, api_key=api_key, app_id=app_id, policy_id=policy_id
        )
    )
    print(f"Saved connection to {path}")
    return 0


def _run_policy(args: argparse.Namespace, app: App) -> int:
    """``policy put <id> --file <path>``, ``get <id>`` and ``rm <id>``."""
    renderer = RichRenderer(theme=app.theme)
    connection = _resolve_saved_connection(args, renderer, app)
    if connection is None:
        return 1
    base_url, api_key = connection
    client = MashHostClient(base_url, api_key=api_key)
    try:
        if args.policy_command == "put":
            text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
            document = json.loads(text)
            if not isinstance(document, dict):
                raise ValueError("the policy file must hold a JSON object")
            policy = client.put_policy(args.policy_id, document)
        elif args.policy_command == "rm":
            client.delete_policy(args.policy_id)
            renderer.info(f"Policy {args.policy_id} deleted, with its sandbox and browser.")
            return 0
        else:
            policy = client.get_policy(args.policy_id)
    except Exception as exc:
        renderer.error(str(exc))
        return 1
    finally:
        client.close()
    print(json.dumps(policy, indent=2))
    return 0


def _keep_subcommands(subparsers: Any, app: App) -> None:
    """Take out the subcommands the app doesn't keep, and their help lines."""
    dropped = {n for n in subparsers.choices if n not in ALWAYS_KEPT and not app.keeps(n)}
    for name in dropped:
        del subparsers.choices[name]
    subparsers._choices_actions = [
        action for action in subparsers._choices_actions if action.dest not in dropped
    ]


def build_parser(app: App = MASH) -> argparse.ArgumentParser:
    mash = app is MASH
    parser = argparse.ArgumentParser(
        prog=app.name,
        description=app.description
        or (
            "Mash CLI for self-hosted deployments and host serving."
            if mash
            else f"{app.name}: a client for a Mash deployment."
        ),
        epilog=f"Documentation: {get_docs_url()}" if mash else None,
    )
    parser.add_argument("--version", action="store_true", help="Show installed mash version and documentation URL.")
    subparsers = parser.add_subparsers(dest="command")

    connect = subparsers.add_parser(
        "connect",
        help="Validate and persist a deployment connection",
    )
    connect.add_argument(
        "--api-base-url",
        default=None,
        help="Mash host base URL, e.g. http://127.0.0.1:8000 (falls back to saved config)",
    )
    connect.add_argument("--api-key", default=None, help="Optional bearer API key")
    connect.add_argument(
        "--app-id",
        default=None,
        help="App that requests and workflow runs act for (falls back to saved config)",
    )
    connect.add_argument(
        "--policy-id",
        default=None,
        help="Policy that requests and workflow runs run under (falls back to saved config)",
    )

    # Every command's connection and identity; `on_host` (repl, run) talks
    # to the host, the others may also name an agent to read.
    on_host = argparse.ArgumentParser(add_help=False)
    on_host.add_argument("--api-base-url", default=None, help="Mash host base URL")
    on_host.add_argument("--api-key", default=None, help="Bearer API key")
    on_host.add_argument(
        "--app-id", default=None, help="App to act for (overrides the saved connection's)"
    )
    on_host.add_argument(
        "--policy-id",
        default=None,
        help="Policy to run under (overrides the saved connection's)",
    )
    common = argparse.ArgumentParser(add_help=False, parents=[on_host])
    common.add_argument("--agent", default=None, help="Agent whose sessions to read")

    subparsers.add_parser("status", parents=[common], help="Show deployment status")
    subparsers.add_parser(
        "browse",
        parents=[common],
        help="Browse the host: the agents and workflows the companion routes to",
    )
    subparsers.add_parser("agents", parents=[common], help="List deployment agents")
    subparsers.add_parser("workflows", parents=[common], help="List deployment workflows")

    subparsers.add_parser("sessions", parents=[common], help="List sessions for an agent")

    history = subparsers.add_parser("history", parents=[common], help="Show session history")
    history.add_argument("--session-id", required=True, help="Remote session id")
    history.add_argument("--limit", type=int, default=None, help="Optional turn limit")

    repl = subparsers.add_parser("repl", parents=[on_host], help="Start an interactive remote REPL")
    session = repl.add_mutually_exclusive_group()
    session.add_argument("--session-id", default=None, help="Remote session id")
    session.add_argument(
        "--continue",
        dest="continue_session",
        action="store_true",
        help="Go on in your most recent session",
    )
    session.add_argument(
        "--resume",
        action="store_true",
        help="Choose one of your earlier sessions to go on in",
    )
    repl.add_argument(
        "--debug",
        action="store_true",
        help="Start at the detail level: each model turn, its thinking, and tool results",
    )

    run = subparsers.add_parser(
        "run",
        parents=[on_host],
        help="Submit one request, print its answer and exit",
        description=(
            "Submit one request, print its answer on stdout and exit. Exit status: "
            "0 completed, 1 failed, 2 the request asked for input (it is cancelled), "
            "130 interrupted."
        ),
    )
    run.add_argument("message", nargs="?", default=None, help="The message; read from stdin when omitted")
    run_session = run.add_mutually_exclusive_group()
    run_session.add_argument("--session-id", default=None, help="Remote session id")
    run_session.add_argument(
        "--continue",
        dest="continue_session",
        action="store_true",
        help="Go on in your most recent session",
    )
    run.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Print each stream event as one JSON object per line",
    )

    workflow = subparsers.add_parser(
        "workflow",
        parents=[common],
        help="Run and schedule workflows; inspect, edit, pause, resume and cancel them",
    )
    workflow_subparsers = workflow.add_subparsers(dest="workflow_command", required=True)
    workflow_subparsers.add_parser("list", help="List the workflows you can run")
    workflow_run = workflow_subparsers.add_parser(
        "run", help="Start a run and follow its steps to the end"
    )
    workflow_run.add_argument("workflow_id")
    workflow_run.add_argument(
        "--input", default=None, help="The workflow's input: a JSON object, or @file to read one"
    )
    workflow_run.add_argument("--dedup-key", default=None, help="A key that names the run")
    workflow_run.add_argument(
        "--no-follow", action="store_true", help="Print the run id and exit without following"
    )
    workflow_schedule = workflow_subparsers.add_parser(
        "schedule", help="Run a workflow at the times of a cron expression, in UTC"
    )
    workflow_schedule.add_argument("workflow_id")
    workflow_schedule.add_argument(
        "--cron", required=True,
        help='Five fields in UTC: minute hour day month weekday, such as "0 7 * * 1-5"',
    )
    workflow_schedule.add_argument(
        "--for", dest="lifetime", default=None,
        help="How long the schedule lasts: 2h, 7d. Needed (at most 24h) when it runs "
        "more than once an hour",
    )
    workflow_schedule.add_argument(
        "--now", action="store_true", help="Start the first run now, not at the first cron time"
    )
    workflow_schedule.add_argument(
        "--dedup-key", default=None, help="A key that allows one open schedule"
    )
    workflow_schedule.add_argument(
        "--input", default=None, help="The workflow's input: a JSON object, or @file to read one"
    )
    workflow_edit = workflow_subparsers.add_parser(
        "edit", help="Change a schedule's cron, end, input or attempts; the rest stay"
    )
    workflow_edit.add_argument("id", metavar="schedule_id")
    workflow_edit.add_argument(
        "--cron", default=None,
        help='Five fields in UTC: minute hour day month weekday, such as "0 7 * * 1-5"',
    )
    edit_end = workflow_edit.add_mutually_exclusive_group()
    edit_end.add_argument(
        "--for", dest="lifetime", default=None, help="End the schedule this long from now: 2h, 7d"
    )
    edit_end.add_argument(
        "--no-end", action="store_true", help="Remove the end: run until cancelled"
    )
    workflow_edit.add_argument(
        "--input", default=None,
        help="The new input, which replaces the old one whole: a JSON object, or @file",
    )
    for sub in (workflow_run, workflow_schedule, workflow_edit):
        sub.add_argument(
            "--attempts", type=int, default=None, help="Tries each step gets (1-5, default 1)"
        )
    workflow_subparsers.add_parser("schedules", help="List the workflow schedules")
    for name, text in (
        ("status", "Show a schedule, or a run's status, steps and result"),
        ("resume", "Resume a paused schedule, or a failed run from its failed step"),
        ("cancel", "End a schedule, or cancel a run that hasn't ended"),
        ("pause", "Pause a schedule"),
    ):
        sub = workflow_subparsers.add_parser(name, help=text)
        if name == "pause":
            sub.add_argument("id", metavar="schedule_id")
        else:
            sub.add_argument(
                "id", metavar="schedule_id|workflow_id",
                help="A schedule id, or a workflow id followed by a run id",
            )
            sub.add_argument("run_id", nargs="?", default=None)

    if app.builtin_commands is not None:
        _keep_subcommands(subparsers, app)

    if not app.operator_commands:
        return parser

    host = subparsers.add_parser("host", help="Host management commands")
    host.set_defaults(handler=lambda _: _print_help(host))
    host_subparsers = host.add_subparsers(dest="host_command")
    add_serve_parser(host_subparsers)

    agent = subparsers.add_parser("agent", help="Agent process commands")
    agent.set_defaults(handler=lambda _: _print_help(agent))
    agent_subparsers = agent.add_subparsers(dest="agent_command")
    add_agent_serve_parser(agent_subparsers)

    policy = subparsers.add_parser(
        "policy", help="Create, replace, read and delete the deployment's policies"
    )
    policy.add_argument("--api-base-url", default=None, help="Mash host base URL")
    policy.add_argument("--api-key", default=None, help="Bearer API key")
    policy.set_defaults(handler=lambda args: _run_policy(args, app))
    # The connection flags also go after the subcommand. SUPPRESS keeps a
    # flag given before it from being reset by the subcommand's default.
    policy_connection = argparse.ArgumentParser(add_help=False)
    policy_connection.add_argument(
        "--api-base-url", default=argparse.SUPPRESS, help="Mash host base URL"
    )
    policy_connection.add_argument("--api-key", default=argparse.SUPPRESS, help="Bearer API key")
    policy_subparsers = policy.add_subparsers(dest="policy_command", required=True)
    policy_put = policy_subparsers.add_parser(
        "put",
        parents=[policy_connection],
        help="Create a policy, or replace the whole of an existing one",
    )
    policy_put.add_argument("policy_id")
    policy_put.add_argument(
        "--file", required=True, help="The policy as a JSON object, or - to read stdin"
    )
    policy_get = policy_subparsers.add_parser(
        "get", parents=[policy_connection], help="Print a policy"
    )
    policy_get.add_argument("policy_id")
    policy_rm = policy_subparsers.add_parser(
        "rm",
        parents=[policy_connection],
        help="Delete a policy with its sandbox and browser profile",
    )
    policy_rm.add_argument("policy_id")

    add_sandbox_parser(
        subparsers, lambda args, renderer: _resolve_saved_connection(args, renderer, app)
    )
    add_browser_parser(subparsers)
    return parser


def load_env_file(argv: Sequence[str]) -> None:
    """Load the nearest ``.env`` from the working directory up; set variables win.

    ``mash agent serve`` is the exception: an agent process runs in the host's
    working directory but takes its environment from the host, which leaves
    out the host secret and the API key. Reading ``.env`` again would put
    them back.
    """
    if list(argv[:2]) == ["agent", "serve"]:
        return
    load_dotenv(find_dotenv(usecwd=True))


def main(argv: Sequence[str] | None = None, *, app: App = MASH) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # Before the parser: its defaults read the environment.
    if app.mash_env:
        load_env_file(argv)
    parser = build_parser(app)
    args = parser.parse_args(argv)

    if args.version:
        if app is MASH:
            print(f"mash {__version__}")
            print(f"Docs: {get_docs_url()}")
        else:
            print(f"{app.name} (mash {__version__})")
        return 0

    if args.command is None and app is not MASH:
        # App clients open on their REPL; a deployment can resolve the target.
        args = parser.parse_args([*argv, "repl"])

    if args.command == "connect":
        return _run_connect(args, app)

    handler: Callable[[argparse.Namespace], int] | None = getattr(args, "handler", None)
    if handler is not None:
        return int(handler(args))

    if args.command is None:
        parser.print_help()
        return 0

    renderer = RichRenderer(theme=app.theme)
    try:
        (
            base_url,
            api_key,
            configured_agent,
            app_id,
            policy_id,
        ) = _resolve_connection(args, app)
    except ValueError as exc:
        renderer.error(str(exc))
        return 1

    client = MashHostClient(base_url, api_key=api_key)
    try:
        if args.command == "browse":
            return _run_browse(client, renderer)

        if args.command == "status":
            health = client.health()
            deployment = health.get("deployment") or {}
            host = deployment.get("host") or {}
            renderer.info(f"Deployment: {base_url}")
            renderer.info(f"Agents: {len(deployment.get('agents') or [])}")
            renderer.info(f"Routes to: {', '.join(host.get('agents') or []) or '(none)'}")
            workflows = host.get("workflows") or []
            if workflows:
                renderer.info(f"Workflows: {', '.join(workflows)}")
            return 0

        if args.command == "agents":
            agents = client.list_agents()
            rows = []
            for agent in agents:
                metadata = agent.get("metadata") or {}
                rows.append(
                    [
                        str(agent.get("agent_id") or ""),
                        str(metadata.get("display_name") or ""),
                    ]
                )
            renderer.table(["Agent", "Name"], rows)
            return 0

        if args.command == "workflows":
            workflows = client.list_workflows()
            rows = []
            for workflow in sorted(
                workflows, key=lambda w: str(w.get("workflow_id") or "")
            ):
                kinds = workflow.get("step_kinds") or {}
                rendered_kinds = ", ".join(
                    f"{count} {kind}"
                    for kind, count in sorted(kinds.items())
                    if isinstance(count, int) and count > 0
                )
                rows.append(
                    [
                        str(workflow.get("workflow_id") or ""),
                        str(workflow.get("step_count") or 0),
                        rendered_kinds,
                    ]
                )
            renderer.table(["Workflow", "Steps", "Kinds"], rows)
            return 0

        # An explicit agent reads that agent; otherwise commands go to the
        # host, through its companion.
        agent_id = (
            COMPANION_AGENT_ID
            if args.command in ("repl", "run")
            else configured_agent or COMPANION_AGENT_ID
        )

        if args.command == "sessions":
            sessions_payload = client.list_sessions(
                agent_id, session_ids=app.session_ids()
            )
            rows = [
                [
                    str(session.get("session_id") or ""),
                    str(session.get("turn_count") or 0),
                    str(session.get("context_tokens") or 0),
                ]
                for session in sessions_payload
            ]
            renderer.table(["Session ID", "Turns", "Context tokens"], rows)
            return 0

        if args.command == "history":
            # Without --agent the session is a conversation: its board's
            # entries, whichever agent wrote them.
            if agent_id == COMPANION_AGENT_ID:
                turns = read_entries(client, args.session_id, last=args.limit)
            else:
                turns = client.get_history(agent_id, args.session_id, limit=args.limit)
            if not turns:
                renderer.warn("No conversation history.")
                return 0
            for index, turn in enumerate(turns, 1):
                renderer.info(f"Turn {index}")
                renderer.print(f"User: {turn['user_message']}")
                renderer.print(f"Agent: {turn['agent_response']}")
            return 0

        if args.command == "run":
            app_id, policy_id = _require_identity(app, app_id, policy_id)
            message = read_message(args.message, sys.stdin)
            session_id = args.session_id
            if args.continue_session:
                earlier = client.list_sessions(
                    COMPANION_AGENT_ID,
                    app_id=app_id,
                    limit=1,
                    session_ids=app.session_ids(),
                )
                session_id = str(earlier[0]["session_id"]) if earlier else None
            return run_once(
                client,
                session_id=session_id or app.new_session(),
                app_id=app_id,
                policy_id=policy_id,
                message=message,
                json_output=args.json_output,
                theme=app.theme,
            )

        if args.command == "workflow":
            return _run_workflow_command(
                client,
                args,
                Target(
                    api_base_url=base_url,
                    agent_id=agent_id,
                    # Never posted to, so not a session the app records.
                    session_id=new_session_id(),
                    app_id=app_id or "",
                    policy_id=policy_id or "",
                ),
                app,
            )

        if args.command == "repl":
            app_id, policy_id = _require_identity(app, app_id, policy_id)
            session_id, title = args.session_id, ""
            if args.continue_session or args.resume:
                earlier = client.list_sessions(
                    COMPANION_AGENT_ID,
                    app_id=app_id,
                    limit=1 if args.continue_session else PICKER_LIMIT,
                    session_ids=app.session_ids(),
                )
                picked = None
                if not earlier:
                    renderer.warn("No earlier sessions. Starting a new one.")
                elif args.continue_session:
                    picked = earlier[0]
                else:
                    try:
                        picked = menu(session_options(earlier), hint=PICKER_HINT).run()
                    except KeyboardInterrupt:
                        return 130
                if picked is not None:
                    session_id, title = str(picked["session_id"]), session_title(picked)
            target = Target(
                api_base_url=base_url,
                session_id=session_id or app.new_session(),
                app_id=app_id,
                policy_id=policy_id,
                resumed=bool(session_id),
                title=title,
            )
            _build_repl(app, client, target, debug=args.debug).run()
            return 0
    except Exception as exc:
        renderer.error(str(exc))
        return 1
    finally:
        client.close()

    parser.print_help()
    return 0
