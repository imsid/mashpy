"""Pilot CLI — the storefront for a Pilot deployment.

Browse the host's agents and workflows with `pilot browse`, and talk to it
with `pilot repl`: the companion routes each message to one of them.
"""

from __future__ import annotations

import argparse
import os
from typing import Any, Sequence

from mash.cli.client import MashHostClient
from mash.cli.config import load_config
from mash.cli.render import RichRenderer
from mash.cli.session import Repl, Target, new_session_id


PILOT_DEFAULT_API_BASE_URL = os.environ.get(
    "PILOT_API_BASE_URL",
    "http://127.0.0.1:8000",
)


def _resolve_connection(args: argparse.Namespace) -> tuple[str, str | None]:
    base_url = (
        args.api_base_url
        or os.environ.get("MASH_API_BASE_URL")
        or PILOT_DEFAULT_API_BASE_URL
    ).strip()
    # `mash connect`'s key, only for the deployment it was saved for.
    saved = load_config()
    saved_key = (
        saved.api_key
        if saved and saved.api_base_url.rstrip("/") == base_url.rstrip("/")
        else None
    )
    api_key = args.api_key or os.environ.get("MASH_API_KEY") or saved_key
    if not base_url:
        raise ValueError(
            "API base URL is required. Use --api-base-url or PILOT_API_BASE_URL."
        )
    return base_url, api_key


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pilot",
        description="Pilot CLI — your self-hosted app store for agents.",
    )
    parser.add_argument("--api-base-url", default=None, help="Mash host base URL")
    parser.add_argument("--api-key", default=None, help="Bearer API key")
    subparsers = parser.add_subparsers(dest="command")

    repl = subparsers.add_parser("repl", help="Talk to the host")
    repl.add_argument("--session-id", default=None, help="Remote session id")
    repl.add_argument(
        "--app-id",
        default=None,
        help="App to act for (falls back to `mash connect --app-id`)",
    )
    repl.add_argument(
        "--policy-id",
        default=None,
        help="Policy to run under (falls back to `mash connect --policy-id`)",
    )

    subparsers.add_parser(
        "browse", help="Browse the agents and workflows the companion routes to"
    )

    return parser


def _agent_listing_rows(agents: list[dict[str, Any]]) -> list[list[str]]:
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


def _workflow_rows(workflows: list[dict[str, Any]]) -> list[list[str]]:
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
    renderer.info("Agents")
    renderer.table(
        ["Agent", "Listing", "Description"], _agent_listing_rows(host.get("agents") or [])
    )
    renderer.info("Workflows")
    members = set(host.get("workflows") or [])
    workflow_rows = _workflow_rows(
        [w for w in client.list_workflows() if w.get("workflow_id") in members]
    )
    if workflow_rows:
        renderer.table(["Workflow", "Steps"], workflow_rows)
    else:
        renderer.info("(none)")
    renderer.info("Talk to them with `pilot repl`.")
    return 0


def _run_repl(args: argparse.Namespace, client: MashHostClient, base_url: str) -> int:
    saved = load_config()
    app_id = args.app_id or (saved.app_id if saved else None)
    policy_id = args.policy_id or (saved.policy_id if saved else None)
    if not app_id or not policy_id:
        raise ValueError(
            "an app id and a policy id are required. Use --app-id and --policy-id, "
            "or `mash connect --app-id <app> --policy-id <policy>`."
        )
    target = Target(
        api_base_url=base_url,
        session_id=args.session_id or new_session_id(),
        app_id=app_id,
        policy_id=policy_id,
    )
    Repl(client, target, app_name="pilot").run()
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    renderer = RichRenderer()

    try:
        if args.command in ("repl", "browse"):
            base_url, api_key = _resolve_connection(args)
            client = MashHostClient(base_url, api_key=api_key)
            try:
                if args.command == "browse":
                    return _run_browse(client, renderer)
                return _run_repl(args, client, base_url)
            finally:
                client.close()
    except Exception as exc:
        renderer.error(str(exc))
        return 1

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
