"""``mash sandbox``: serve and manage per-policy sandboxes.

``serve`` runs inside a sandbox. ``ls``, ``shell`` and ``stop`` run on the
Docker host: they find sandboxes by their ``mash.sandbox.policy`` label, so no
host connection is needed. ``--namespace`` (or ``MASH_SANDBOX_NAMESPACE``)
picks a deployment's sandboxes.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from datetime import datetime, timezone
from typing import Any

from mash.sandbox.daemon import (
    MASH_SANDBOX_TOKEN_ENV,
    SANDBOX_PORT,
    WORKSPACES_ROOT,
    SandboxDaemon,
    resolve_sandbox_token,
)
from mash.sandbox.agent_users import UID_MAP
from mash.sandbox.docker_engine import DockerEngine, DockerEngineError
from mash.sandbox.docker import sandbox_name, start_sandbox, stop_sandbox
from mash.sandbox.provider import NAMESPACE_LABEL, POLICY_LABEL, resolve_namespace

from .render import RichRenderer

ADMIN_HISTORY = f"{WORKSPACES_ROOT}/.admin_history"


def add_sandbox_parser(subparsers) -> None:
    sandbox = subparsers.add_parser("sandbox", help="Serve and manage per-policy sandboxes")
    sandbox_subparsers = sandbox.add_subparsers(dest="sandbox_command")
    sandbox.set_defaults(handler=lambda _: (sandbox.print_help(), 0)[1])

    serve = sandbox_subparsers.add_parser(
        "serve", help="Run the sandbox daemon (inside a sandbox)"
    )
    serve.add_argument("--host", default="0.0.0.0", help="Bind host")
    serve.add_argument("--port", type=int, default=SANDBOX_PORT, help="Bind port")
    serve.add_argument(
        "--workspaces",
        default=WORKSPACES_ROOT,
        help="Directory holding one folder per agent",
    )
    serve.set_defaults(handler=_run_serve)

    ls = sandbox_subparsers.add_parser("ls", help="List sandboxes")
    _add_namespace_argument(ls)
    ls.set_defaults(handler=_run_ls)

    shell = sandbox_subparsers.add_parser(
        "shell", help="Open a shell in a policy's sandbox, starting it if stopped"
    )
    shell.add_argument("policy_id")
    shell.add_argument(
        "--agent", default=None, help="Run as this agent's uid, in its folder"
    )
    shell.add_argument("--root", action="store_true", help="Open a root shell")
    _add_namespace_argument(shell)
    shell.set_defaults(handler=_run_shell)

    stop = sandbox_subparsers.add_parser(
        "stop", help="Stop a policy's sandbox; its next use starts it again"
    )
    stop.add_argument("policy_id")
    _add_namespace_argument(stop)
    stop.set_defaults(handler=_run_stop)


def _add_namespace_argument(parser) -> None:
    parser.add_argument(
        "--namespace",
        default=None,
        help="Deployment sandbox namespace (or set MASH_SANDBOX_NAMESPACE; default mash)",
    )


def _run_serve(args) -> int:
    import uvicorn

    token = resolve_sandbox_token()
    if token is None:
        raise SystemExit(f"sandbox token is required. Set {MASH_SANDBOX_TOKEN_ENV}.")
    daemon = SandboxDaemon(token=token, workspaces_root=args.workspaces)
    uvicorn.run(daemon.app, host=args.host, port=args.port)
    return 0


def _uptime(started_at: str, running: bool) -> str:
    if not running or not started_at:
        return "-"
    # Docker reports nanoseconds; fromisoformat takes up to microseconds.
    trimmed = started_at.split(".")[0].rstrip("Z")
    started = datetime.fromisoformat(trimmed).replace(tzinfo=timezone.utc)
    seconds = int((datetime.now(timezone.utc) - started).total_seconds())
    hours, rest = divmod(seconds, 3600)
    return f"{hours}h{rest // 60:02d}m"


async def _list_rows(namespace: str) -> list[list[str]]:
    engine = DockerEngine()
    try:
        rows: list[list[str]] = []
        containers = await engine.list_containers(
            labels=[POLICY_LABEL, f"{NAMESPACE_LABEL}={namespace}"]
        )
        for summary in sorted(containers, key=lambda c: c["Labels"][POLICY_LABEL]):
            details: dict[str, Any] = await engine.inspect_container(summary["Id"]) or {}
            state = details.get("State") or {}
            rows.append(
                [
                    summary["Labels"][POLICY_LABEL],
                    str(state.get("Status") or summary.get("State") or ""),
                    _uptime(str(state.get("StartedAt") or ""), bool(state.get("Running"))),
                    str(details.get("Name") or "").lstrip("/"),
                ]
            )
        return rows
    finally:
        await engine.close()


def _run_ls(args) -> int:
    renderer = RichRenderer()
    try:
        rows = asyncio.run(_list_rows(resolve_namespace(args.namespace)))
    except (DockerEngineError, ValueError) as exc:
        renderer.error(str(exc))
        return 1
    if not rows:
        renderer.info("No sandboxes.")
        return 0
    renderer.table(["Policy", "Status", "Uptime", "Container and volume"], rows)
    return 0


async def _start(policy_id: str, namespace: str) -> None:
    engine = DockerEngine()
    try:
        await start_sandbox(engine, policy_id, namespace=namespace)
    finally:
        await engine.close()


def _run_shell(args) -> int:
    renderer = RichRenderer()
    if not args.agent and not args.root:
        renderer.error("name an agent with --agent, or open a root shell with --root")
        return 1
    if shutil.which("docker") is None:
        renderer.error("the docker CLI is required for `mash sandbox shell`")
        return 1
    try:
        namespace = resolve_namespace(args.namespace)
        name = sandbox_name(args.policy_id, namespace)
        asyncio.run(_start(args.policy_id, namespace))
    except (DockerEngineError, ValueError) as exc:
        renderer.error(str(exc))
        return 1
    uid = None
    if not args.root:
        mapped = subprocess.run(
            ["docker", "exec", "-u", "root", name, "cat", f"{WORKSPACES_ROOT}/{UID_MAP}"],
            capture_output=True,
            text=True,
            check=False,
        )
        uid = agent_uid_from_map(mapped.stdout, args.agent)
        if uid is None:
            renderer.error(f"agent '{args.agent}' has not used this sandbox yet")
            return 1
    # Every shell, root's or an agent's, appends to one history file.
    subprocess.run(
        [
            "docker", "exec", "-u", "root", name, "sh", "-c",
            f'touch "{ADMIN_HISTORY}" && chmod 0666 "{ADMIN_HISTORY}"',
        ],
        check=False,
    )
    os.execvp("docker", _shell_argv(name, args.agent, uid=uid))
    return 0  # pragma: no cover - execvp does not return


def agent_uid_from_map(text: str, agent_id: str) -> int | None:
    """The agent's uid in the sandbox's uid map, or None when it has none."""
    try:
        uid = json.loads(text or "{}").get(agent_id)
    except (ValueError, AttributeError):
        return None
    return int(uid) if isinstance(uid, int) else None


def _shell_argv(name: str, agent_id: str | None, *, uid: int | None) -> list[str]:
    """A shell as ``uid`` in the agent's folder, or as root when ``uid`` is None."""
    folder = f"{WORKSPACES_ROOT}/{agent_id}" if agent_id else WORKSPACES_ROOT
    # docker exec copies the container's environment, token included. Drop it,
    # or the agent's code could read it from this shell's /proc/<pid>/environ
    # while the session is open.
    return [
        "docker", "exec", "-it",
        "-u", "root" if uid is None else f"{uid}:{uid}",
        "-w", folder,
        "-e", f"HISTFILE={ADMIN_HISTORY}",
        "-e", "PROMPT_COMMAND=history -a",
        name, "env", "-u", MASH_SANDBOX_TOKEN_ENV, "/bin/bash",
    ]


def _run_stop(args) -> int:
    renderer = RichRenderer()

    async def _stop(policy_id: str, namespace: str) -> None:
        engine = DockerEngine()
        try:
            await stop_sandbox(engine, policy_id, namespace=namespace)
        finally:
            await engine.close()

    try:
        namespace = resolve_namespace(args.namespace)
        name = sandbox_name(args.policy_id, namespace)
        asyncio.run(_stop(args.policy_id, namespace))
    except (DockerEngineError, ValueError) as exc:
        renderer.error(str(exc))
        return 1
    renderer.info(f"Stopped {name} and removed its network; its volume is kept.")
    return 0


__all__ = ["add_sandbox_parser"]
