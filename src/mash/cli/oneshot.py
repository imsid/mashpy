"""``mash run``: post one event to the host, print its answer, exit.

The answer goes to stdout as plain Markdown text and nothing else does, so the
command can be piped. Progress (one line per tool call) goes to stderr when
stderr is a terminal. ``--json`` prints every stream event as one JSON object
per line instead.

Exit status: 0 completed, 1 failed or cancelled, 2 the request asked the user
something (it is cancelled, since nobody is there to answer), 130 Ctrl-C.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import signal
import sys
import time
import uuid
from typing import Mapping, TextIO

from rich.console import Console

from mash.agents.companion import COMPANION_AGENT_ID

from .client import MashHostClient, MashHostClientError
from .mention import host_agents, split_mention
from .render import OutputPrinter, RichRenderer, ToolLine, rich_theme
from .views import (
    COMPLETED,
    Interaction,
    RequestView,
    Routed,
    Tool,
    answer_text,
    reduce,
)

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_NEEDS_INPUT = 2
EXIT_INTERRUPTED = 130


def read_message(argument: str | None, stdin: TextIO) -> str:
    """The message: the argument, or all of stdin when it is not a terminal."""
    if argument is not None and argument.strip():
        return argument.strip()
    if stdin.isatty():
        raise ValueError("give a message as an argument or on stdin")
    message = stdin.read().strip()
    if not message:
        raise ValueError("the message is empty")
    return message


def _submit(
    client: MashHostClient,
    *,
    session_id: str,
    app_id: str,
    policy_id: str,
    message: str,
    agent_id: str | None,
) -> tuple[str, str]:
    """Post the message as an event; returns (event_id, request_id)."""
    event_id = str(uuid.uuid4())
    accepted = client.post_event(
        session_id,
        event_id=event_id,
        app_id=app_id,
        policy_id=policy_id,
        message=message,
        agent_id=agent_id,
    )
    return event_id, str(accepted.get("request_id") or "")


async def _run(
    client: MashHostClient,
    *,
    session_id: str,
    app_id: str,
    policy_id: str,
    message: str,
    agent_id: str | None,
    json_output: bool,
    stdout: TextIO,
    stderr: TextIO,
    theme: Mapping[str, str] | None,
    tool_lines: Mapping[str, ToolLine] | None,
) -> int:
    event_id, request_id = await asyncio.to_thread(
        lambda: _submit(
            client,
            session_id=session_id,
            app_id=app_id,
            policy_id=policy_id,
            message=message,
            agent_id=agent_id,
        )
    )
    view = RequestView(
        agent_id=COMPANION_AGENT_ID,
        request_id=request_id,
        event_id=event_id,
        started_at=time.monotonic(),
    )
    progress = None
    if not json_output and stderr.isatty():
        progress = OutputPrinter(
            RichRenderer(Console(file=stderr, theme=rich_theme(theme), highlight=False)),
            tool_lines=tool_lines,
        )
    asked: Interaction | None = None
    try:
        async for event in client.event_events(session_id, event_id):
            if json_output:
                stdout.write(json.dumps(event, ensure_ascii=True, default=str) + "\n")
                stdout.flush()
            for output in reduce(view, event, time.monotonic()):
                if isinstance(output, Interaction):
                    asked = output
                elif progress is not None and isinstance(output, (Routed, Tool)):
                    progress.print(output, time.monotonic())
            if asked is not None:
                break
    except asyncio.CancelledError:
        with contextlib.suppress(MashHostClientError):
            await asyncio.to_thread(client.cancel_event, session_id, event_id)
        stderr.write("Interrupted. The request was cancelled.\n")
        return EXIT_INTERRUPTED

    if asked is not None:
        with contextlib.suppress(MashHostClientError):
            await asyncio.to_thread(client.cancel_event, session_id, event_id)
        prompt = str(asked.payload.get("prompt") or "input required")
        stderr.write(
            f"The request asked for input and was cancelled: {prompt}\n"
            "Run it in `mash repl` to answer.\n"
        )
        return EXIT_NEEDS_INPUT
    if view.status != COMPLETED:
        stderr.write(f"{view.error or f'the request was {view.status}'}\n")
        return EXIT_FAILED
    if not json_output:
        stdout.write(answer_text(view).rstrip("\n") + "\n")
        stdout.flush()
    return EXIT_OK


def run_once(
    client: MashHostClient,
    *,
    session_id: str,
    app_id: str,
    policy_id: str,
    message: str,
    json_output: bool = False,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    theme: Mapping[str, str] | None = None,
    tool_lines: Mapping[str, ToolLine] | None = None,
) -> int:
    """Run one request to its end; returns the process exit status.

    A message that starts with ``@agent`` goes to that agent of the host.
    """
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    agent_id = None
    if message.startswith("@"):
        try:
            agents = [agent for agent, _ in host_agents(client.get_host())]
            agent_id, message = split_mention(message, agents)
        except (MashHostClientError, ValueError) as exc:
            stderr.write(f"{exc}\n")
            return EXIT_FAILED

    async def main() -> int:
        task: asyncio.Task[int] = asyncio.ensure_future(
            _run(
                client,
                session_id=session_id,
                app_id=app_id,
                policy_id=policy_id,
                message=message,
                agent_id=agent_id,
                json_output=json_output,
                stdout=stdout,
                stderr=stderr,
                theme=theme,
                tool_lines=tool_lines,
            )
        )
        loop = asyncio.get_running_loop()
        handled = False
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
            # Ctrl-C cancels the request before the command exits.
            loop.add_signal_handler(signal.SIGINT, task.cancel)
            handled = True
        try:
            return await task
        except asyncio.CancelledError:
            return EXIT_INTERRUPTED
        finally:
            if handled:
                loop.remove_signal_handler(signal.SIGINT)

    try:
        return asyncio.run(main())
    except MashHostClientError as exc:
        stderr.write(f"{exc}\n")
        return EXIT_FAILED


__all__ = ["run_once", "read_message", "EXIT_OK", "EXIT_FAILED", "EXIT_NEEDS_INPUT", "EXIT_INTERRUPTED"]
