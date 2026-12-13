"""``mash sandbox``: serve and manage per-policy sandboxes.

``serve`` runs inside a sandbox. ``ls``, ``shell`` and ``stop`` ask the host,
through ``/api/v1/sandboxes``, so they work with whatever provider the host
runs sandboxes on. They take the host's connection like ``mash policy``:
``--api-base-url`` and ``--api-key``, the environment, or ``mash connect``.
``shell`` needs a host with ``MASH_SANDBOX_SHELL=1``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import shutil
import signal
import sys
import time
from typing import Any, Callable, Optional, Union

from mash.sandbox.daemon import (
    MASH_SANDBOX_TOKEN_ENV,
    SANDBOX_PORT,
    WORKSPACES_ROOT,
    SandboxDaemon,
    resolve_sandbox_token,
)

from .client import MashHostClient, MashHostClientError
from .render import RichRenderer

#: Resolves the host's base URL and API key from the parsed arguments,
#: reporting a missing URL through the renderer; None when there is none.
Connect = Callable[[argparse.Namespace, RichRenderer], Optional[tuple[str, Optional[str]]]]


def add_sandbox_parser(subparsers, connect: Connect) -> None:
    sandbox = subparsers.add_parser("sandbox", help="Serve and manage per-policy sandboxes")
    sandbox.add_argument("--api-base-url", default=None, help="Mash host base URL")
    sandbox.add_argument("--api-key", default=None, help="Bearer API key")
    sandbox_subparsers = sandbox.add_subparsers(dest="sandbox_command")
    sandbox.set_defaults(handler=lambda _: (sandbox.print_help(), 0)[1])
    # The connection flags also go after the subcommand. SUPPRESS keeps a
    # flag given before it from being reset by the subcommand's default.
    connection = argparse.ArgumentParser(add_help=False)
    connection.add_argument("--api-base-url", default=argparse.SUPPRESS, help="Mash host base URL")
    connection.add_argument("--api-key", default=argparse.SUPPRESS, help="Bearer API key")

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

    ls = sandbox_subparsers.add_parser("ls", parents=[connection], help="List sandboxes")
    ls.set_defaults(handler=lambda args: _run_ls(args, connect))

    shell = sandbox_subparsers.add_parser(
        "shell",
        parents=[connection],
        help="Open a shell in a policy's sandbox, starting it if stopped",
    )
    shell.add_argument("policy_id")
    shell.add_argument(
        "--agent", default=None, help="Run as this agent's uid, in its folder"
    )
    shell.add_argument("--root", action="store_true", help="Open a root shell")
    shell.set_defaults(handler=lambda args: _run_shell(args, connect))

    stop = sandbox_subparsers.add_parser(
        "stop",
        parents=[connection],
        help="Stop a policy's sandbox; its next use starts it again",
    )
    stop.add_argument("policy_id")
    stop.set_defaults(handler=lambda args: _run_stop(args, connect))


def _run_serve(args) -> int:
    import uvicorn

    token = resolve_sandbox_token()
    if token is None:
        raise SystemExit(f"sandbox token is required. Set {MASH_SANDBOX_TOKEN_ENV}.")
    daemon = SandboxDaemon(token=token, workspaces_root=args.workspaces)
    uvicorn.run(daemon.app, host=args.host, port=args.port)
    return 0


def _uptime(started_at: Any, running: bool) -> str:
    if not running or not isinstance(started_at, (int, float)):
        return "-"
    seconds = max(0, int(time.time() - started_at))
    hours, rest = divmod(seconds, 3600)
    return f"{hours}h{rest // 60:02d}m"


def sandbox_rows(sandboxes: list[dict[str, Any]]) -> list[list[str]]:
    """``ls``'s table rows from ``GET /api/v1/sandboxes``."""
    rows = []
    for row in sandboxes:
        running = bool(row.get("running"))
        in_flight = int(row.get("in_flight") or 0)
        rows.append(
            [
                str(row.get("policy_id") or ""),
                str(row.get("status") or ("running" if running else "stopped")),
                _uptime(row.get("started_at"), running),
                f"{in_flight} call{'' if in_flight == 1 else 's'}" if in_flight else "-",
                str(row.get("name") or ""),
            ]
        )
    return rows


def _client(args, connect: Connect, renderer: RichRenderer) -> MashHostClient | None:
    connection = connect(args, renderer)
    if connection is None:
        return None
    base_url, api_key = connection
    return MashHostClient(base_url, api_key=api_key)


def _run_ls(args, connect: Connect) -> int:
    renderer = RichRenderer()
    client = _client(args, connect, renderer)
    if client is None:
        return 1
    try:
        sandboxes = client.list_sandboxes()
    except Exception as exc:
        renderer.error(str(exc))
        return 1
    finally:
        client.close()
    if not sandboxes:
        renderer.info("No sandboxes.")
        return 0
    renderer.table(["Policy", "Status", "Uptime", "In use", "Name"], sandbox_rows(sandboxes))
    return 0


def _run_stop(args, connect: Connect) -> int:
    renderer = RichRenderer()
    client = _client(args, connect, renderer)
    if client is None:
        return 1
    try:
        client.stop_sandbox(args.policy_id)
    except Exception as exc:
        renderer.error(str(exc))
        return 1
    finally:
        client.close()
    renderer.info(f"Stopped the sandbox of {args.policy_id}; its files are kept.")
    return 0


def _run_shell(args, connect: Connect) -> int:
    renderer = RichRenderer()
    if bool(args.agent) == bool(args.root):
        renderer.error("name an agent with --agent, or open a root shell with --root")
        return 1
    if not sys.stdin.isatty():
        renderer.error("`mash sandbox shell` needs a terminal")
        return 1
    client = _client(args, connect, renderer)
    if client is None:
        return 1
    cols, rows = shutil.get_terminal_size()
    query = {
        "term": os.environ.get("TERM") or "xterm-256color",
        "cols": str(cols),
        "rows": str(rows),
        **({"agent": args.agent} if args.agent else {"root": "1"}),
    }
    url, headers = client.sandbox_shell_url(args.policy_id, query)
    try:
        code, reason = asyncio.run(run_terminal(url, headers))
    except ShellRefused as exc:
        renderer.error(_refusal(exc, client))
        return 1
    finally:
        client.close()
    return shell_exit(code, reason, renderer)


class ShellRefused(RuntimeError):
    """The host would not open the shell; ``status`` is its HTTP status, if any."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _refusal(exc: ShellRefused, client: MashHostClient) -> str:
    """Why the host refused. A websocket to a route the host does not serve is
    refused with 403 like a wrong key, so a 403 asks an HTTP route which it was."""
    if exc.status != 403:
        return str(exc)
    try:
        client.list_sandboxes()
    except MashHostClientError as error:
        if error.status_code == 401:
            return "the host refused the API key"
    except Exception:
        pass
    return "this host does not allow shells: start it with MASH_SANDBOX_SHELL=1"


def shell_exit(code: int | None, reason: str, renderer: RichRenderer) -> int:
    """The command's exit status from how the shell's socket closed."""
    if code == 1000 and reason.startswith("exit "):
        with contextlib.suppress(ValueError, IndexError):
            return int(reason.split()[1])
        return 0
    if code in (1000, None) and not reason:
        return 0
    renderer.error(reason or f"the shell closed ({code})")
    return 1


async def run_terminal(url: str, headers: dict[str, str]) -> tuple[int | None, str]:
    """Bridge this terminal to the shell at ``url`` until it closes.

    Returns the socket's close code and reason.
    """
    import termios
    import tty

    import websockets

    try:
        ws = await websockets.connect(url, additional_headers=headers, max_size=None)
    except websockets.exceptions.InvalidStatus as exc:
        status = exc.response.status_code
        raise ShellRefused(f"the host refused the shell ({status})", status) from exc
    except OSError as exc:
        raise ShellRefused(f"cannot reach the host: {exc}") from exc

    loop = asyncio.get_running_loop()
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    # Keystrokes go up as bytes, a resize as JSON text.
    outgoing: asyncio.Queue[Union[bytes, str]] = asyncio.Queue()

    def typed() -> None:
        outgoing.put_nowait(os.read(fd, 4096))

    def resized() -> None:
        cols, rows = shutil.get_terminal_size()
        outgoing.put_nowait(json.dumps({"resize": [cols, rows]}))

    async def to_shell() -> None:
        while (message := await outgoing.get()) != b"":
            await ws.send(message)

    async def from_shell() -> None:
        out = sys.stdout.buffer
        async for message in ws:
            out.write(message if isinstance(message, bytes) else message.encode())
            out.flush()

    tty.setraw(fd)
    loop.add_reader(fd, typed)
    with contextlib.suppress(NotImplementedError, AttributeError):
        loop.add_signal_handler(signal.SIGWINCH, resized)
    tasks = (asyncio.ensure_future(to_shell()), asyncio.ensure_future(from_shell()))
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        loop.remove_reader(fd)
        with contextlib.suppress(NotImplementedError, AttributeError):
            loop.remove_signal_handler(signal.SIGWINCH)
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await ws.close()
    return ws.close_code, ws.close_reason or ""


__all__ = ["ShellRefused", "add_sandbox_parser", "run_terminal", "sandbox_rows", "shell_exit"]
