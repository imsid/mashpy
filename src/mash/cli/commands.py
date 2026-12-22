"""Command system for CLI applications."""

from __future__ import annotations

import asyncio
import inspect
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Protocol, Union

from mash.logging.events import CommandEvent

from .client import MashHostClient
from .render import RichRenderer


@dataclass
class CLIContext:
    """Context for CLI operations."""

    api_base_url: str
    agent_id: str
    session_id: str
    app_id: str
    policy_id: str
    client: MashHostClient
    renderer: RichRenderer
    session_ids: Dict[str, str] = field(default_factory=dict)
    # Requests go to the host, through its companion, rather than to one agent.
    on_host: bool = False
    last_request_id: str | None = None
    # False when one command runs outside a REPL (``mash workflow ...``), so
    # nothing reads this session afterwards.
    interactive: bool = True
    # Send a message as if the user had typed it, with the event's metadata:
    # ``await ctx.send("Book a demo", metadata={"command": "demo"})``. It is
    # shown, answered, queued behind a running request and retried like any
    # other message. For async handlers; set by the REPL.
    send: SendMessage | None = None


class SendMessage(Protocol):
    def __call__(
        self, message: str, *, metadata: dict[str, Any] | None = None
    ) -> Awaitable[None]: ...


# A handler is a plain function, which the REPL runs in a worker thread so a
# slow host call never freezes the input, or a coroutine function, which runs
# on the REPL's event loop and may follow streams and ask the user things.
CommandHandler = Callable[["CLIContext", List[str]], Union[None, Awaitable[None]]]


class ExitRepl(Exception):
    """Raised by a command to leave the REPL."""


class SupportsCommandEventLogger(Protocol):
    """Minimal command-event logger interface."""

    def emit(self, event: CommandEvent) -> object:
        """Emit one command event."""


@dataclass(frozen=True)
class Command:
    """Command definition."""

    name: str
    help: str
    handler: CommandHandler
    aliases: tuple[str, ...] = ()
    # The heading /help lists the command under; "" lists it under "More".
    group: str = ""


class CommandRegistry:
    """Registry for managing commands."""

    def __init__(
        self,
        agent_id: str,
        event_logger: Optional[SupportsCommandEventLogger],
        session_id: str,
    ) -> None:
        """Initialize command registry.

        Args:
            event_logger: Eevent logger for logging command execution.
            session_id: session ID for event logging.
            agent_id: agent id for event logging.
        """
        self._commands: Dict[str, Command] = {}
        self._lookup: Dict[str, Command] = {}
        self._event_logger = event_logger
        self._session_id = session_id
        self._agent_id = agent_id

    def _emit_event(self, event: CommandEvent) -> None:
        if self._event_logger is None:
            return
        result = self._event_logger.emit(event)
        if not inspect.isawaitable(result):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(result)
        else:
            loop.create_task(result)

    def register(self, command: Command) -> None:
        """Register a command.

        Args:
            command: Command to register.

        Raises:
            ValueError: If command name is empty or already registered.
        """
        name = self._normalize(command.name)
        if not name:
            raise ValueError("Command name cannot be empty")

        if name in self._commands:
            raise ValueError(f"Command '{name}' is already registered")

        self._commands[name] = command
        self._lookup[name] = command

        # Register aliases
        for alias in command.aliases:
            alias_key = self._normalize(alias)
            if alias_key:
                self._lookup[alias_key] = command

    def unregister(self, name: str) -> None:
        """Unregister a command.

        Args:
            name: Command name to unregister.
        """
        name = self._normalize(name)
        self._commands.pop(name, None)
        # Remove from lookup
        to_remove = [k for k, v in self._lookup.items() if v.name == name]
        for k in to_remove:
            self._lookup.pop(k, None)

    def get(self, name: str) -> Command | None:
        """Get a command by name or alias.

        Args:
            name: Command name or alias.

        Returns:
            Command if found, None otherwise.
        """
        return self._lookup.get(self._normalize(name))

    def list_commands(self) -> List[Command]:
        """List all registered commands.

        Returns:
            List of commands sorted by name.
        """
        return sorted(self._commands.values(), key=lambda c: c.name)

    async def execute(self, ctx: CLIContext, line: str) -> bool:
        """Execute a command if the line is a command.

        Args:
            ctx: CLI context.
            line: Input line.

        Returns:
            True if line was a command, False otherwise.
        """
        line = line.strip()
        if not line or not line.startswith("/"):
            return False

        # Parse command
        payload = line[1:].strip()
        if not payload:
            ctx.renderer.warn("Unknown command. Try /help.")
            return True

        parts = payload.split()
        cmd_name = parts[0]
        args = parts[1:]

        # Find command
        command = self.get(cmd_name)
        if not command:
            ctx.renderer.warn(f"Unknown command: /{cmd_name}. Try /help.")
            return True

        # Execute command with logging
        start_time = time.time()
        command_name = f"/{command.name}"
        args_str = " ".join(args)

        # Log command start
        if self._event_logger:
            self._emit_event(
                CommandEvent(
                    event_type="command.start",
                    agent_id=self._agent_id,
                    session_id=getattr(ctx, "session_id", None) or self._session_id,
                    command_name=command_name,
                    args=args_str,
                )
            )

        try:
            if inspect.iscoroutinefunction(command.handler):
                await command.handler(ctx, args)
            else:
                await asyncio.to_thread(command.handler, ctx, args)

            # Log command completion
            if self._event_logger:
                self._emit_event(
                    CommandEvent(
                        event_type="command.complete",
                        agent_id=self._agent_id,
                        session_id=getattr(ctx, "session_id", None) or self._session_id,
                        command_name=command_name,
                        duration_ms=int((time.time() - start_time) * 1000),
                    )
                )
        except ExitRepl:
            raise
        except Exception as e:
            ctx.renderer.error(f"Command failed: {str(e)}")

            # Log command error
            if self._event_logger:
                self._emit_event(
                    CommandEvent(
                        event_type="command.error",
                        agent_id=self._agent_id,
                        session_id=getattr(ctx, "session_id", None) or self._session_id,
                        command_name=command_name,
                        error=str(e),
                        duration_ms=int((time.time() - start_time) * 1000),
                    )
                )

        return True

    @staticmethod
    def _normalize(name: str) -> str:
        """Normalize command name."""
        return name.lower().strip()
