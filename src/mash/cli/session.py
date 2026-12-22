"""The interactive REPL for a Mash deployment.

One asyncio loop runs everything. The input stays open while requests run:
each request the REPL follows is a task that reads its event stream, updates a
``RequestView`` and prints what finished above the input. prompt_toolkit draws
the live rows, the input box (the input between two rules) and, under it, the
status bar or the open ``/`` or ``@`` menu; rich prints finished output above
them, so the box stays at the bottom and the conversation scrolls up.

On a host the REPL also follows the session's new events. A workflow run's or
schedule's exit event is the workflow manager's report on it: it is followed
in the foreground like a message, when nothing else is there, so a report
never prints inside another answer. The status bar counts the session's
running workflow runs and active schedules, read again when a report comes
or the workflow manager's turn ends; nothing polls.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import signal
import sys
import time
import uuid
import webbrowser
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from prompt_toolkit import PromptSession
from prompt_toolkit.application import Application, get_app
from prompt_toolkit.clipboard import Clipboard
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import ANSI, to_formatted_text
from prompt_toolkit.history import History
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.patch_stdout import patch_stdout
from prompt_toolkit.styles import Style
from rich.console import Console
from rich.markup import escape

from mash.agents.companion import COMPANION_AGENT_ID
from mash.agents.workflow_manager import WORKFLOW_MANAGER_AGENT_ID

from .ask import menu
from .client import MashHostClient, MashHostClientError
from .command_log import RemoteCommandEventLogger
from .commands import CLIContext, Command, CommandRegistry, ExitRepl
from .input import (
    CONTINUATION,
    PROMPT,
    InputLine,
    MenuEntry,
    fit_input_box,
    history_path,
    menu_rows,
)
from .mention import host_agents, split_mention, typed_message
from .render import (
    Fragments,
    OutputPrinter,
    RichRenderer,
    clip,
    fmt_tokens,
    live_rows,
    prompt_style_rules,
    rule,
    status_bar,
)
from .sessions import PICKER_HINT, PICKER_LIMIT, session_options, session_title
from .slash import register_default_commands
from .views import (
    CANCELLED,
    COMPLETED,
    FAILED,
    Ack,
    End,
    Interaction,
    Output,
    RequestView,
    ToolCall,
    answer_text,
    final_text,
    reduce,
)

# Events a session lists per page when it is replayed.
REPLAY_PAGE = 500
# Event statuses whose request has ended: replayed from their stream.
_CLOSED_EVENTS = frozenset({"completed", "failed", "cancelled"})
# The source of a workflow run's or schedule's exit event.
_WORKFLOW_SOURCE = "workflow"
# Run statuses before a run ends.
_RUN_OPEN = frozenset({"queued", "running"})


def _is_report(record: dict[str, Any]) -> bool:
    """Whether a session event is a workflow run's or schedule's exit event."""
    return record.get("source") == _WORKFLOW_SOURCE


def report_line(record: dict[str, Any]) -> str:
    """An exit event's message without its output: the report says what it found."""
    return str(record.get("message") or "").split(" Output:")[0]


def shown_message(record: dict[str, Any]) -> str:
    """What the REPL shows for an event: its report line, or the message as typed."""
    return report_line(record) if _is_report(record) else typed_message(record)


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" + ("" if count == 1 else "s")

# A second Ctrl-C within this many seconds of the first leaves the REPL.
EXIT_CONFIRM_SECONDS = 2.0
REFRESH_SECONDS = 0.1
# At most this many redraws a second, however fast text streams.
MAX_REDRAWS_PER_SECOND = 30


def new_session_id() -> str:
    """A new session's id when the app makes up none of its own."""
    return str(uuid.uuid4())


@dataclass(frozen=True)
class Target:
    """What the REPL talks to: a host, through its companion.

    Each message is an event in ``session_id``, for ``app_id`` under
    ``policy_id``.
    """

    api_base_url: str
    session_id: str
    app_id: str
    policy_id: str
    agent_id: str = COMPANION_AGENT_ID
    # The session has earlier turns: the REPL starts by showing the last two.
    resumed: bool = False
    # The session's first message, for the header line.
    title: str = ""


@dataclass(frozen=True)
class _Interrupted:
    """The input was closed so the loop can ask something; ``draft`` was typed."""

    draft: str


# A fenced code block's body.
_CODE_BLOCK = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)

# The first argument each built-in command offers in the menu.
ARGUMENT_MENUS: dict[str, tuple[MenuEntry, ...]] = {
    "workflow": (
        ("list", "The workflows you can run"),
        ("run", "Start a run: run <workflow_id> [--input JSON]"),
        ("schedule", "Schedule runs: schedule <workflow_id> --cron 0 7 * * * [--for 2h] [--now]"),
        ("schedules", "Every workflow schedule"),
        ("edit", "Change a schedule: edit <schedule_id> [--cron ...] [--for 2h | --no-end] [--input JSON]"),
        ("runs", "This conversation's schedules and runs, and their reports"),
        ("status", "Status: status <schedule_id> | status <workflow_id> <run_id>"),
        ("pause", "Pause a schedule: pause <schedule_id>"),
        ("resume", "Resume: resume <schedule_id> | resume <workflow_id> <run_id>"),
        ("cancel", "Cancel: cancel <schedule_id> | cancel <workflow_id> <run_id>"),
    ),
    "memory": (
        ("add", "Pin a fact: add <text>"),
        ("forget", "Remove an entry: forget <id>"),
    ),
    "browser": (("forget", "Sign out of a site: forget <site>"),),
    "copy": (("code", "The last code block of the last answer"),),
}

# An open question was closed because its interaction no longer waits.
_CLOSED: Any = object()
# The approval menu's entry that prints the call's full arguments.
_VIEW_CALL: Any = object()


def _merge(fragments: Any) -> Fragments:
    """Fragments with runs of one style joined.

    The ANSI parser gives one fragment per character, and prompt_toolkit lays
    out each one on every redraw: a long block slowed the stream down.
    """
    merged: Fragments = []
    for fragment in fragments:
        style, text = fragment[0], fragment[1]
        if merged and merged[-1][0] == style:
            merged[-1] = (style, merged[-1][1] + text)
        else:
            merged.append((style, text))
    return merged


class Repl:
    """Interactive session with a Mash deployment."""

    def __init__(
        self,
        client: MashHostClient,
        target: Target,
        *,
        debug: bool = False,
        app_name: str = "mash",
        theme: Mapping[str, str] | None = None,
        new_session: Callable[[], str] = new_session_id,
        list_sessions: Callable[[], list[str] | None] = lambda: None,
        console: Console | None = None,
        history: History | Path | None = None,
        clipboard: Clipboard | None = None,
        input: Any = None,
        output: Any = None,
    ) -> None:
        self.client = client
        self.target = target
        self.app_name = app_name
        # The detail level: each model turn and tool results.
        self.detail = debug
        # Makes the id of the session /new starts.
        self.new_session = new_session
        # The ids of the sessions /resume may list; None for all of the app's.
        self.list_sessions = list_sessions
        self.renderer = RichRenderer(console, theme=theme)
        self.printer = OutputPrinter(self.renderer, detail=lambda: self.detail)
        self.command_registry = CommandRegistry(
            agent_id=target.agent_id,
            event_logger=RemoteCommandEventLogger(
                client, agent_id=target.agent_id
            ),
            session_id=target.session_id,
        )
        self.context = CLIContext(
            api_base_url=target.api_base_url,
            agent_id=target.agent_id,
            session_id=target.session_id,
            app_id=target.app_id,
            policy_id=target.policy_id,
            client=client,
            renderer=self.renderer,
            session_ids={target.agent_id: target.session_id},
            on_host=target.agent_id == COMPANION_AGENT_ID,
            send=self.send,
        )
        self._workflow_result_renderers: dict[str, Callable[[dict[str, Any]], None]] = {}
        # The request whose rows are in the live area, and the task reading it.
        self.foreground: RequestView | None = None
        self._foreground_task: asyncio.Task[None] | None = None
        # The last answer printed in the foreground, for /copy.
        self.last_answer = ""
        # Messages typed while a request ran, sent in order when it ends.
        self.queue: list[str] = []
        # The events of the queued messages, posted at once, in queue order.
        self._queued_events: list[str] = []
        # The last message sent and its metadata, for /retry.
        self._last_message = ""
        self._last_metadata: dict[str, Any] | None = None
        # The host's agents ``(agent_id, display name)``, for ``@agent``:
        # read when the REPL starts, or when a message first names one.
        self._agents: list[tuple[str, str]] | None = None
        # The seq of the last session event the REPL has: the session's
        # event stream goes on after it.
        self.events_seq = 0
        # The events in the queue or the foreground that are workflow reports.
        self._reports: set[str] = set()
        # The task following the session's new events.
        self._watch_task: asyncio.Task[None] | None = None
        # The session's running one-off workflow runs and active schedules.
        self._workflows_running = 0
        self._schedules_active = 0
        # A message's or report's request being looked up, before it is followed.
        self._starting = False
        # Interactions waiting for the user, oldest first.
        self._interactions: deque[Interaction] = deque()
        # The interaction being asked and the application asking it.
        self._asking: tuple[Interaction, Application[Any]] | None = None
        self._draft = ""
        self._title = target.title
        self._resumed = target.resumed
        self._exit_armed_at: float | None = None
        self._flash: tuple[str, float] | None = None
        # The session's input, output and cached input tokens, for the status bar.
        self._session_tokens: tuple[int, int, int] | None = None
        self._side_tasks: set[asyncio.Task[Any]] = set()
        # Sent messages that hold pastes -> what the input showed for them.
        self._typed: dict[str, str] = {}
        # The live area's last drawing of the unfinished block, and its key.
        self._streaming_cache: tuple[tuple[Any, ...], Fragments] | None = None
        self._style = Style.from_dict(prompt_style_rules(theme))
        # The input is opened when the REPL runs, so a Repl can be built (to
        # register commands, or in tests) without a terminal.
        self._history = history
        self._clipboard = clipboard
        self._terminal = {"input": input, "output": output}
        self._input: InputLine | None = None
        self._ask_session_: PromptSession[str] | None = None
        register_default_commands(self)
        self._argument_menus = dict(ARGUMENT_MENUS)

    @property
    def input(self) -> InputLine:
        """The input line, opened on first use."""
        if self._input is None:
            self._input = InputLine(
                history=self._history or history_path(self.app_name),
                commands=self._command_menu,
                arguments=self._argument_menu,
                agents=lambda: list(self._agents or ()),
                clipboard=self._clipboard,
                key_bindings=self._key_bindings(),
                **self._terminal,
            )
            app = self._input.session.app
            # A sent line leaves the input; the REPL prints it when it is
            # sent (a queued message, when its turn comes), so the live rows
            # above the input never land in the scrollback with it.
            app.erase_when_done = True
            app.min_redraw_interval = 1 / MAX_REDRAWS_PER_SECOND
        return self._input

    @property
    def _ask_session(self) -> PromptSession[str]:
        """Where an interaction's answer is typed.

        A session of its own, so answers stay out of the message history.
        """
        if self._ask_session_ is None:
            self._ask_session_ = PromptSession(**self._terminal)
            fit_input_box(self._ask_session_)
            # The answer prints as "→ answer" once sent; the box goes.
            self._ask_session_.app.erase_when_done = True
        return self._ask_session_

    # --- small helpers ---------------------------------------------------

    @staticmethod
    def now() -> float:
        return time.monotonic()

    def register_command(self, command: Command) -> None:
        self.command_registry.register(command)

    def drop_command(self, name: str) -> None:
        """Take out a built-in command and its argument menu, so an app's own
        command can use the name."""
        self.command_registry.unregister(name)
        self._argument_menus.pop(name, None)

    def register_workflow_result_renderer(
        self, workflow_id: str, fn: Callable[[dict[str, Any]], None]
    ) -> None:
        """Register a renderer for a completed workflow result."""
        self._workflow_result_renderers[workflow_id] = fn

    def render_workflow_result(self, workflow_id: str, data: dict[str, Any]) -> None:
        """Render a workflow result using a registered renderer or JSON fallback."""
        fn = self._workflow_result_renderers.get(workflow_id)
        if fn is not None:
            fn(data)
        else:
            self.renderer.markdown(f"```json\n{json.dumps(data, indent=2)}\n```")

    def _command_menu(self) -> list[MenuEntry]:
        return [
            (command.name, command.help)
            for command in self.command_registry.list_commands()
        ]

    def _argument_menu(self, command: str, typed: Sequence[str]) -> list[MenuEntry]:
        """The menu for a command's next argument."""
        if not typed:
            return list(self._argument_menus.get(command, ()))
        return []

    def running(self) -> bool:
        """Whether a foreground request is running."""
        return self.foreground is not None and not self.foreground.ended

    def idle(self) -> bool:
        """Nothing in the foreground, nothing queued, nothing to ask."""
        return (
            not self._busy()
            and not self.queue
            and not self._interactions
        )

    def _busy(self) -> bool:
        """Whether the foreground is taken, or being taken."""
        return self._foreground_task is not None or self._starting

    def flash(self, text: str, seconds: float = EXIT_CONFIRM_SECONDS) -> None:
        """Show ``text`` in the status bar for a moment."""
        self._flash = (text, self.now() + seconds)
        self._invalidate()

    def _invalidate(self) -> None:
        if self._input is None:
            return
        app = self._input.session.app
        if app.is_running:
            app.invalidate()

    # --- the live area and status bar -------------------------------------

    def _width(self) -> int:
        try:
            return get_app().output.get_size().columns
        except Exception:
            return 80

    def _streaming(self, width: int) -> Fragments:
        """The answer's unfinished block, drawn as it will print."""
        view = self.foreground
        if view is None or view.ended or not view.tail.strip():
            return []
        try:
            height = get_app().output.get_size().rows
        except Exception:
            height = 24
        # Leave room for the rows, the input and the status bar.
        room = max(3, height - 8)
        gap = self.renderer.gap_before_markdown()
        key = (view.tail, width, room, gap)
        if self._streaming_cache is not None and self._streaming_cache[0] == key:
            return self._streaming_cache[1]
        rendered = self.renderer.render_markdown(view.tail, width).rstrip("\n")
        lines = rendered.split("\n")
        if len(lines) > room:
            lines = lines[-room:]
        text = ("\n" if gap else "") + "\n".join(lines) + "\n"
        fragments = _merge(to_formatted_text(ANSI(text)))
        self._streaming_cache = (key, fragments)
        return fragments

    def _message(self) -> Fragments:
        try:
            if get_app().is_done:
                return []
        except Exception:
            pass
        width = self._width()
        rows = self._streaming(width) + live_rows(
            self.foreground,
            self.now(),
            width,
            queued=self.queue,
        )
        return rows + rule(width) + [("", "\n"), ("class:prompt", PROMPT)]

    def _toolbar(self) -> Fragments:
        """Under the input box: the open menu, or the status bar."""
        width = self._width()
        under = menu_rows(self.input.session.default_buffer, width) or self._status(width)
        return rule(width) + [("", "\n")] + under

    def _status(self, width: int) -> Fragments:
        ctx = self.context
        parts = [ctx.app_id]
        if self._flash is not None and self._flash[1] > self.now():
            parts.append(self._flash[0])
        else:
            self._flash = None
            if self._session_tokens and any(self._session_tokens):
                tokens_in, tokens_out, cached = self._session_tokens
                parts.append(
                    f"{fmt_tokens(tokens_in)} in · {fmt_tokens(tokens_out)} out · "
                    f"{fmt_tokens(cached)} cached"
                )
            if self._workflows_running:
                parts.append(_plural(self._workflows_running, "workflow") + " running")
            if self._schedules_active:
                parts.append(_plural(self._schedules_active, "schedule") + " active")
            if self.detail:
                parts.append("detail")
            if self.running():
                parts.append("ctrl-c to cancel")
            else:
                parts.append("/help")
        return status_bar(parts, width)

    # --- keys ---------------------------------------------------------------

    def _key_bindings(self) -> KeyBindings:
        bindings = KeyBindings()
        running = Condition(self.running)
        empty = Condition(lambda: not get_app().current_buffer.text)

        @bindings.add("c-c")
        def _interrupt(event: KeyPressEvent) -> None:
            buffer = event.current_buffer
            if buffer.text:
                buffer.reset()
                self._exit_armed_at = None
                return
            if self.running():
                self.cancel_foreground()
                return
            armed = self._exit_armed_at
            if armed is not None and self.now() - armed <= EXIT_CONFIRM_SECONDS:
                event.app.exit(exception=EOFError())
                return
            self._exit_armed_at = self.now()
            self.flash("press ctrl-c again to exit")

        @bindings.add("escape", filter=running)
        def _cancel(event: KeyPressEvent) -> None:
            del event
            self.cancel_foreground()

        @bindings.add("c-o")
        def _detail(event: KeyPressEvent) -> None:
            del event
            self.detail = not self.detail
            self.flash("detail on" if self.detail else "detail off")

        @bindings.add("c-l")
        def _clear(event: KeyPressEvent) -> None:
            event.app.renderer.clear()

        # The last queued message can be taken back to edit; a report can't.
        editable = Condition(
            lambda: bool(self.queue) and self._queued_events[-1] not in self._reports
        )

        @bindings.add("up", filter=empty & editable)
        def _edit_queued(event: KeyPressEvent) -> None:
            # The message was posted: cancel its event, and edit its text.
            event_id = self._queued_events.pop()
            self._spawn(
                asyncio.to_thread(self.client.cancel_event, self.context.session_id, event_id)
            )
            event.current_buffer.insert_text(self.queue.pop())

        return bindings

    def _spawn(self, coroutine: Any) -> None:
        """Run a coroutine in the background; an error it raises is printed."""
        task = asyncio.get_running_loop().create_task(coroutine)
        self._side_tasks.add(task)

        def _done(done: asyncio.Task[Any]) -> None:
            self._side_tasks.discard(done)
            if not done.cancelled() and done.exception() is not None:
                self.renderer.error(f"Error: {done.exception()}")

        task.add_done_callback(_done)

    # --- submitting and following requests --------------------------------

    def host_agents(self) -> list[tuple[str, str]]:
        """The host's agents, read from the host the first time."""
        if self._agents is None:
            self._agents = host_agents(self.client.get_host())
        return self._agents

    def _split(self, message: str) -> tuple[str | None, str]:
        """The agent ``@agent message`` names and the message; see ``split_mention``."""
        if not message.startswith("@"):
            return None, message
        return split_mention(message, [agent_id for agent_id, _ in self.host_agents()])

    def post_message(
        self, ctx: CLIContext, message: str, metadata: dict[str, Any] | None = None
    ) -> tuple[str, str]:
        """Post a message as an event in the session; ``(event_id, request_id)``.

        A message that starts with ``@agent`` goes to that agent.
        """
        agent_id, text = self._split(message)
        event_id = str(uuid.uuid4())
        accepted = self.client.post_event(
            ctx.session_id,
            event_id=event_id,
            app_id=ctx.app_id,
            policy_id=ctx.policy_id,
            message=text,
            agent_id=agent_id,
            **({"metadata": metadata} if metadata is not None else {}),
        )
        request_id = str(accepted.get("request_id") or "")
        ctx.last_request_id = request_id or None
        self._last_message, self._last_metadata = message, metadata
        return event_id, request_id

    async def send(self, message: str, *, metadata: dict[str, Any] | None = None) -> None:
        """Post a message now; it waits in the session's queue behind a running one.

        An ``@agent`` that is not one of the host's agents is refused here,
        before the message is shown or posted.
        """
        await asyncio.to_thread(self._split, message)
        if self._busy():
            event_id, _ = await asyncio.to_thread(
                self.post_message, self.context, message, metadata
            )
            self.queue.append(message)
            self._queued_events.append(event_id)
            self._invalidate()
            return
        await self._start(message, metadata=metadata)

    async def _start(
        self,
        message: str,
        event_id: str | None = None,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Follow a message's event: one posted now, or one that waited in the
        queue, or a workflow report."""
        ctx = self.context
        self._starting = True
        try:
            if event_id in self._reports:
                self.renderer.report(escape(message))
            else:
                self.renderer.echo(self._typed.pop(message, message), PROMPT, CONTINUATION)
            if event_id is None:
                event_id, request_id = await asyncio.to_thread(
                    self.post_message, ctx, message, metadata
                )
            else:
                request_id = str(
                    (
                        await asyncio.to_thread(self.client.get_event, ctx.session_id, event_id)
                    ).get("request_id")
                    or ""
                )
            view = RequestView(
                agent_id=ctx.agent_id,
                request_id=request_id,
                event_id=event_id,
                started_at=self.now(),
            )
            self._follow_in_foreground(view)
        finally:
            self._starting = False

    def _follow_in_foreground(self, view: RequestView, *, after: int = 0) -> None:
        self.foreground = view
        self._foreground_task = asyncio.get_running_loop().create_task(
            self._follow(view, after=after)
        )
        self._invalidate()

    async def _follow(self, view: RequestView, *, after: int = 0) -> None:
        """Read a request's stream to its end, then print how it ended."""
        try:
            await self._read_stream(view, after=after)
        except asyncio.CancelledError:
            # Leaving the REPL: the request itself keeps running.
            raise
        except Exception as exc:
            view.status = FAILED
            view.error = str(exc)
            view.ended_at = self.now()
        self._print_end(view)
        self._drop_interactions(view)
        final_session_id = (view.session_id or "").strip()
        if final_session_id and view.status == COMPLETED:
            self.context.session_id = final_session_id
            self.context.session_ids[view.agent_id] = final_session_id
        self._invalidate()
        self._reports.discard(view.event_id or "")
        await self._refresh_session_tokens()
        if view.routed_agent == WORKFLOW_MANAGER_AGENT_ID:
            # The manager may have started, paused or cancelled a run.
            await self._refresh_workflows()
        # Cleared last, so the REPL is not idle while the lines above run.
        queued = (self.queue.pop(0), self._queued_events.pop(0)) if self.queue else None
        self._foreground_task = None
        self._invalidate()
        if queued is not None:
            try:
                await self._start(*queued)
            except Exception as exc:
                self.renderer.error(f"Error: {exc}")

    async def _refresh_session_tokens(self) -> None:
        """Read the session's input, output and cached tokens for the status
        bar; best effort."""
        ctx = self.context
        try:
            info = await asyncio.to_thread(
                self.client.get_session, ctx.agent_id, ctx.session_id
            )
        except Exception:
            return
        usage = info.get("usage") or {}
        counts = tuple(
            usage.get(key) for key in ("input_tokens", "output_tokens", "cache_read_tokens")
        )
        if all(isinstance(count, int) for count in counts):
            self._session_tokens = counts

    async def _refresh_workflows(self) -> None:
        """Count the session's running one-off runs and active schedules, for
        the status bar; best effort."""
        ctx = self.context
        if not ctx.on_host:
            return
        session_id = ctx.session_id
        try:
            runs, schedules = await asyncio.gather(
                asyncio.to_thread(self.client.list_session_runs, session_id),
                asyncio.to_thread(
                    lambda: self.client.list_workflow_schedules(origin_session_id=session_id)
                ),
            )
        except Exception:
            return
        if session_id != ctx.session_id:
            return
        self._workflows_running = sum(
            1 for run in runs if not run.get("schedule_id") and run.get("status") in _RUN_OPEN
        )
        self._schedules_active = sum(1 for s in schedules if s.get("status") == "active")
        self._invalidate()

    def _watch_session(self) -> None:
        """Follow the session's new events from ``events_seq``, in place of
        any session followed before."""
        self._stop_watching()
        if self.context.on_host:
            self._watch_task = asyncio.get_running_loop().create_task(self._watch())

    def _stop_watching(self) -> None:
        if self._watch_task is not None:
            self._watch_task.cancel()
            self._watch_task = None

    async def _watch(self) -> None:
        """Take each workflow report the session's event stream brings."""
        session_id = self.context.session_id
        try:
            async for record in self.client.session_events(
                session_id, after_seq=self.events_seq
            ):
                self.events_seq = max(self.events_seq, int(record.get("seq") or 0))
                if _is_report(record):
                    await self._take_report(record)
                    await self._refresh_workflows()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.renderer.warn(f"Workflow reports won't show here as they come: {exc}")

    async def _take_report(self, record: dict[str, Any]) -> None:
        """Follow a report now when the foreground is free, else queue it."""
        event_id = str(record.get("event_id") or "")
        if not event_id or event_id in self._reports:
            return
        self._reports.add(event_id)
        line = report_line(record)
        if self._busy():
            self.queue.append(line)
            self._queued_events.append(event_id)
            self._invalidate()
            return
        await self._start(line, event_id)

    async def _read_stream(self, view: RequestView, *, after: int = 0) -> None:
        """Read a message's event stream, or a request's own stream."""
        if view.event_id is not None:
            stream = self.client.event_events(
                self.context.session_id, view.event_id, after=after
            )
        else:
            stream = self.client.request_events(view.agent_id, view.request_id, after=after)
        async for event in stream:
            for output in reduce(view, event, self.now()):
                self._handle(output)
            self._invalidate()
        if not view.ended:
            raise MashHostClientError("the stream ended before the request did")

    def _handle(self, output: Output) -> None:
        """Print an output, and act on the ones that need more than printing."""
        if isinstance(output, Interaction):
            self._interactions.append(output)
            self._wake_input()
            return
        if isinstance(output, Ack):
            self._acknowledged(output)
            return
        if isinstance(output, End):
            return
        self.printer.print(output, self.now())

    def _print_end(self, view: RequestView) -> None:
        if view.status == COMPLETED:
            if view is self.foreground:
                self.last_answer = answer_text(view)
            text = final_text(view)
            if text:
                self.renderer.markdown(text)
            elif not view.response_streamed.strip():
                self.renderer.warn("(no response)")
            self.printer.summary(view, self.now())
        elif view.status == CANCELLED:
            self.renderer.warn("Request cancelled.")
        else:
            self.renderer.error(f"✗ {view.error or 'request failed'}")
        self.renderer.print()

    # --- /retry, /compact, /copy -----------------------------------------------

    def _foreground_busy(self) -> bool:
        if self._foreground_task is None:
            return False
        self.renderer.error(
            "A request is running. Wait for it, or press Ctrl-C to cancel it."
        )
        return True

    async def retry(self) -> None:
        """``/retry``: send the last message again, as a new event."""
        if self._foreground_busy():
            return
        if not self._last_message:
            self.renderer.warn("Nothing to retry yet.")
            return
        await self._start(self._last_message, metadata=self._last_metadata)

    async def compact(self) -> None:
        """``/compact``: have the agent summarize the session's history."""
        ctx = self.context
        if self._foreground_busy():
            return
        result = await asyncio.to_thread(
            self.client.compact_session, ctx.agent_id, ctx.session_id
        )
        summary = str(result.get("summary_text") or "").strip()
        if not summary:
            self.renderer.warn("Nothing to summarize yet.")
            return
        self.renderer.info("Session summarized. Later requests start from:")
        self.renderer.muted(escape(clip(summary, 600)))
        await self._refresh_session_tokens()

    def copy_last(self, *, code: bool = False) -> None:
        """``/copy``: the last answer, or its last code block, to the clipboard."""
        text = self.last_answer
        if not text.strip():
            self.renderer.warn("No answer to copy yet.")
            return
        what = "the last answer"
        if code:
            blocks = _CODE_BLOCK.findall(text)
            if not blocks:
                self.renderer.warn("The last answer has no code block.")
                return
            text, what = blocks[-1].rstrip("\n"), "the last code block"
        clipboard = self.input.session.clipboard
        clipboard.set_text(text)
        if getattr(clipboard, "system", True):
            self.renderer.info(f"Copied {what} ({len(text)} characters).")
        else:
            self.renderer.warn(
                "No system clipboard here. Ctrl-Y pastes "
                f"{what} into the input."
            )

    # --- cancel ---------------------------------------------------------------

    def cancel_foreground(self) -> None:
        """Ask the host to cancel the foreground message's event."""
        view = self.foreground
        if view is None or view.ended or view.event_id is None:
            return
        self.flash("cancelling…")
        self._spawn(
            asyncio.to_thread(self.client.cancel_event, self.context.session_id, view.event_id)
        )

    # --- interactions --------------------------------------------------------

    def _wake_input(self) -> None:
        """Close the open input so the loop can ask the waiting interaction."""
        if self._input is None:
            return
        app = self._input.session.app
        if app.is_running and not app.is_done:
            with contextlib.suppress(Exception):
                app.exit(result=_Interrupted(app.current_buffer.text))  # type: ignore[arg-type]

    def _pre_run(self) -> None:
        # An interaction that arrived between the loop's check and the input
        # opening: close the input again right away.
        if self._interactions:
            self._wake_input()

    def _drop_interactions(self, view: RequestView) -> None:
        """Forget interactions of a request the REPL stopped following."""
        self._interactions = deque(
            item for item in self._interactions if item.view is not view
        )
        if self._asking is not None and self._asking[0].view is view:
            self._close_ask()

    def _acknowledged(self, ack: Ack) -> None:
        """An interaction closed: drop it if still unasked, report a timeout."""
        interaction_id = str(ack.payload.get("interaction_id") or "")
        self._interactions = deque(
            item
            for item in self._interactions
            if str(item.payload.get("interaction_id") or "") != interaction_id
        )
        asking = self._asking
        if asking is not None and asking[0].view is ack.view and (
            str(asking[0].payload.get("interaction_id") or "") == interaction_id
        ):
            # Answered somewhere else, or timed out, while its menu was open.
            self._close_ask()
        if ack.payload.get("timed_out"):
            self.renderer.warn(f"  Interaction {interaction_id} timed out")

    def _close_ask(self) -> None:
        """Close the open question: its interaction no longer waits."""
        if self._asking is None:
            return
        app = self._asking[1]
        if app is not None and app.is_running and not app.is_done:
            with contextlib.suppress(Exception):
                app.exit(result=_CLOSED)

    async def _run_ask(self, interaction: Interaction, app: Application[Any]) -> Any:
        """Run one question's application; ``_CLOSED`` when it was closed for it."""
        self._asking = (interaction, app)
        try:
            return await app.run_async()
        finally:
            self._asking = None

    async def _choose(
        self,
        interaction: Interaction,
        options: list[tuple[Any, str]],
        *,
        multiple: bool = False,
    ) -> Any:
        return await self._run_ask(
            interaction,
            menu(options, multiple=multiple, style=self._style, **self._terminal),
        )

    async def _ask_line(self, interaction: Interaction) -> Any:
        session = self._ask_session
        self._asking = (interaction, session.app)
        try:
            answer = await session.prompt_async(
                lambda: rule(self._width()) + [("", "\n"), ("class:prompt", "  › ")],
                bottom_toolbar=lambda: rule(self._width()),
                style=self._style,
            )
        finally:
            self._asking = None
        return answer if answer is _CLOSED else str(answer).strip()

    def _approval_calls(self, interaction: Interaction) -> list[ToolCall]:
        """The tool calls an approval is about, from the turn that asked.

        Only the calls the interaction lists are returned: other calls of the
        turn need no approval.
        """
        asked = {
            str(call.get("id") or "")
            for call in list(interaction.payload.get("tool_calls") or [])
            if isinstance(call, dict)
        }
        return [
            ToolCall(
                call_id=call["id"],
                name=call["name"],
                arguments=call["arguments"],
                started_at=self.now(),
                preview=call["preview"],
            )
            for call in interaction.view.pending_tool_calls
            if call["id"] in asked
        ]

    async def _ask(self, interaction: Interaction) -> Any:
        """Ask the user one interaction; return the response to post."""
        payload = interaction.payload
        interaction_type = str(payload.get("type") or "info")
        prompt = str(payload.get("prompt") or "Input required:")
        schema = payload.get("schema")
        options = list(schema.get("options") or []) if isinstance(schema, dict) else []
        if self._interactions:
            prompt = f"{prompt} · {len(self._interactions)} more waiting"
        self.renderer.section(escape(prompt))

        if interaction_type == "browser":
            # Each link is made when asked for, and lasts a few minutes.
            link = await asyncio.to_thread(
                self.client.handoff_link,
                self.context.session_id,
                str(interaction.view.event_id),
                str(payload.get("interaction_id") or ""),
            )
            url = str(link.get("url") or "")
            self.renderer.link(f"  Open: {url}")
            with contextlib.suppress(Exception):
                webbrowser.open(url)
            return await self._choose(
                interaction,
                [("done", "Done, continue"), ("cancel", "Cancel the sign-in")],
            )

        if interaction_type == "approval":
            # The prompt names each call by its preview.
            calls = self._approval_calls(interaction)
            choices: list[tuple[Any, str]] = [
                ("approve", "Approve"),
                ("deny", "Deny"),
                ("skip", "Skip"),
            ]
            if calls:
                choices.append((_VIEW_CALL, "View the full call"))
            while True:
                answer = await self._choose(interaction, choices)
                if answer is not _VIEW_CALL:
                    return answer
                for call in calls:
                    self.renderer.markdown(
                        f"```json\n{json.dumps({call.name: call.arguments}, indent=2, default=str)}\n```"
                    )

        if interaction_type == "choice" and options:
            multiple = not isinstance(schema, dict) or schema.get("type") != "enum"
            return await self._choose(
                interaction,
                [(option, str(option)) for option in options],
                multiple=multiple,
            )

        return await self._ask_line(interaction)

    async def _answer_next(self) -> None:
        """Ask the oldest waiting interaction and post the answer.

        Ctrl-C cancels the request that asked. Ctrl-D raises ``EOFError``.
        """
        interaction = self._interactions.popleft()
        view = interaction.view
        try:
            response = await self._ask(interaction)
        except KeyboardInterrupt:
            self.renderer.warn("  Cancelling the request.")
            try:
                await asyncio.to_thread(
                    self.client.cancel_event, self.context.session_id, str(view.event_id)
                )
            except MashHostClientError as exc:
                self.renderer.warn(f"  Could not cancel: {exc}")
            return
        if response is _CLOSED:
            self.renderer.muted("  No longer waiting for an answer.")
            return
        shown = ", ".join(map(str, response)) if isinstance(response, list) else str(response)
        self.renderer.muted("  → " + escape(shown))
        try:
            await asyncio.to_thread(
                lambda: self.client.answer_event(
                    self.context.session_id,
                    str(view.event_id),
                    interaction_id=str(interaction.payload.get("interaction_id") or ""),
                    response=response,
                )
            )
        except MashHostClientError as exc:
            self.renderer.warn(f"  The answer was not accepted: {exc}")

    # --- the loop ------------------------------------------------------------

    async def _read(self) -> str | None:
        """One message from the input, or None when the loop took it back."""
        draft, self._draft = self._draft, ""
        result = await self.input.session.prompt_async(
            self._message,
            bottom_toolbar=self._toolbar,
            style=self._style,
            refresh_interval=REFRESH_SECONDS,
            default=draft,
            pre_run=self._pre_run,
        )
        if isinstance(result, _Interrupted):
            self._draft = result.draft
            return None
        message = self.input.finish(result)
        # The message is printed as typed: a collapsed paste stays collapsed.
        if message and result.strip() != message:
            self._typed[message] = result.strip()
        return message

    @contextlib.contextmanager
    def _sigint_cancels(self, task: asyncio.Task[Any]) -> Iterator[None]:
        """While a command runs outside the input, Ctrl-C cancels that command."""
        loop = asyncio.get_running_loop()
        try:
            loop.add_signal_handler(signal.SIGINT, task.cancel)
        except (NotImplementedError, RuntimeError, ValueError):
            yield
            return
        try:
            yield
        finally:
            loop.remove_signal_handler(signal.SIGINT)

    async def run_command(self, line: str) -> None:
        """Run one ``/command`` line."""
        task = asyncio.ensure_future(self.command_registry.execute(self.context, line))
        with self._sigint_cancels(task):
            try:
                await task
            except asyncio.CancelledError:
                if not task.cancelled():
                    raise
                self.renderer.warn("Interrupted.")
        if line.split()[0] == "/workflow":
            # It may have started, paused or cancelled one of the session's runs.
            await self._refresh_workflows()

    def _banner(self) -> None:
        ctx = self.context
        title = f" · {escape(clip(self._title, 40))}" if self._title else ""
        self.renderer.muted(
            f"{self.app_name} · {ctx.app_id} · {ctx.policy_id}{title} · /help for commands"
        )

    # --- sessions -------------------------------------------------------------

    def _session_events(self) -> list[dict[str, Any]]:
        """Every event of the session, in ``seq`` order."""
        events: list[dict[str, Any]] = []
        after = 0
        while True:
            page = self.client.list_events(
                self.context.session_id, after_seq=after, limit=REPLAY_PAGE
            )
            events.extend(page)
            if len(page) < REPLAY_PAGE:
                return events
            after = int(page[-1].get("seq") or after)

    def _replay_output(self, output: Output) -> None:
        """Print a replayed output as it showed live: a question with the
        answer it got, not a prompt."""
        if isinstance(output, Interaction):
            prompt = str(output.payload.get("prompt") or "Input required:")
            self.renderer.section(escape(prompt))
            return
        if isinstance(output, Ack):
            if output.payload.get("timed_out"):
                interaction_id = str(output.payload.get("interaction_id") or "")
                self.renderer.warn(f"  Interaction {interaction_id} timed out")
                return
            response = output.payload.get("response")
            if response is not None:
                shown = (
                    ", ".join(map(str, response)) if isinstance(response, list) else str(response)
                )
                self.renderer.muted("  → " + escape(shown))
            return
        if isinstance(output, End):
            return
        self.printer.print(output, self.now())

    async def _replay_event(self, record: dict[str, Any]) -> RequestView:
        """Print one finished event as it ran: its message, then its stream
        through the same reducer and printer as a live request."""
        ctx = self.context
        view = RequestView(
            agent_id=ctx.agent_id,
            request_id=str(record.get("request_id") or ""),
            event_id=str(record.get("event_id") or ""),
            started_at=float(record.get("started_at") or record.get("received_at") or 0.0),
        )
        if _is_report(record):
            self.renderer.report(escape(report_line(record)))
        else:
            self.renderer.echo(typed_message(record), PROMPT, CONTINUATION)
        try:
            async for frame in self.client.event_events(ctx.session_id, view.event_id):
                for output in reduce(view, frame, self.now()):
                    self._replay_output(output)
        except MashHostClientError as exc:
            self.renderer.warn(f"Could not replay this message: {exc}")
            return view
        # Its own times, not the replay's, for the detail level's summary.
        closed_at = record.get("closed_at")
        if closed_at:
            view.ended_at = float(closed_at)
        self._print_end(view)
        return view

    async def _replay(self) -> None:
        """Print the session as it ran, then pick up what still runs in it.

        Each finished event replays its stream, so routes, tool calls,
        questions and answers show as they did live. A running event is
        followed in the foreground from its first frame; queued ones wait in
        the queue behind it.
        """
        ctx = self.context
        try:
            events = await asyncio.to_thread(self._session_events)
        except MashHostClientError as exc:
            self.renderer.warn(f"Could not read the session: {exc}")
            return
        if events:
            # The session's event stream goes on after the events read here.
            self.events_seq = max(int(e.get("seq") or 0) for e in events)
        live: list[dict[str, Any]] = []
        for record in events:
            if live or str(record.get("status") or "") not in _CLOSED_EVENTS:
                live.append(record)
                continue
            view = await self._replay_event(record)
            if view.status == COMPLETED:
                self.last_answer = answer_text(view)
            if not _is_report(record):
                self._last_message = typed_message(record) or self._last_message
                metadata = record.get("metadata")
                self._last_metadata = metadata if isinstance(metadata, dict) else None
        if not live:
            return
        for record in live:
            if _is_report(record):
                self._reports.add(str(record.get("event_id") or ""))
        first, *queued = live
        for record in queued:
            self.queue.append(shown_message(record))
            self._queued_events.append(str(record.get("event_id") or ""))
        if _is_report(first):
            self.renderer.report(escape(report_line(first)))
        else:
            self.renderer.echo(typed_message(first), PROMPT, CONTINUATION)
        self._follow_in_foreground(
            RequestView(
                agent_id=ctx.agent_id,
                request_id=str(first.get("request_id") or ""),
                event_id=str(first.get("event_id") or ""),
                started_at=float(first.get("started_at") or first.get("received_at") or self.now()),
            )
        )

    async def switch_session(
        self, session_id: str, *, resumed: bool, title: str = ""
    ) -> bool:
        """Go on in another session, or a new one, as if the REPL had started
        in it: the screen is cleared and the session replayed as it ran."""
        if self._foreground_busy():
            return False
        ctx = self.context
        ctx.session_id = session_id
        ctx.session_ids[ctx.agent_id] = session_id
        ctx.last_request_id = None
        self._title = title
        self._session_tokens = None
        self.last_parent = None
        self.foreground = None
        self.last_answer = ""
        self._last_message, self._last_metadata = "", None
        self._stop_watching()
        self.events_seq = 0
        self._reports.clear()
        self._workflows_running = self._schedules_active = 0
        self.queue.clear()
        self._queued_events.clear()
        self.renderer.clear(scrollback=True)
        with contextlib.suppress(Exception):
            get_app().renderer.clear()
        self._banner()
        if resumed:
            await self._replay()
            await self._refresh_session_tokens()
        await self._refresh_workflows()
        self._watch_session()
        self._invalidate()
        return True

    async def pick_session(self) -> None:
        """``/resume``: choose one of the app's sessions and go on in it."""
        ctx = self.context
        # The app's own call runs here, not in a worker thread: its store may
        # belong to this thread.
        try:
            session_ids = self.list_sessions()
        except Exception as exc:
            self.renderer.error(f"Could not list sessions: {exc}")
            return
        sessions = await asyncio.to_thread(
            lambda: self.client.list_sessions(
                ctx.agent_id,
                app_id=ctx.app_id,
                limit=PICKER_LIMIT,
                session_ids=session_ids,
            )
        )
        others = [s for s in sessions if s.get("session_id") != ctx.session_id]
        if not others:
            self.renderer.warn("No earlier sessions.")
            return
        app = menu(
            session_options(others),
            hint=PICKER_HINT,
            style=self._style,
            **self._terminal,
        )
        try:
            session = await app.run_async()
        except KeyboardInterrupt:
            self.renderer.muted("Kept the current session.")
            return
        await self.switch_session(
            str(session["session_id"]), resumed=True, title=session_title(session)
        )

    def _piped(self) -> bool:
        """Whether messages come from a pipe or a file, not a terminal."""
        if self._terminal["input"] is not None:
            return False
        try:
            return not sys.stdin.isatty()
        except (AttributeError, ValueError):
            return True

    async def _run_piped(self) -> None:
        """Read one message or command per line of stdin, each run to its end.

        There is no input line to draw, so nothing is live: output is printed
        as it finishes. Nobody is there to answer an interaction, so a request
        that asks one is cancelled.
        """
        loop = asyncio.get_running_loop()
        self._banner()
        if self._resumed:
            await self._replay()
        try:
            while True:
                line = await loop.run_in_executor(None, sys.stdin.readline)
                if not line:
                    break
                text = line.strip()
                if not text:
                    continue
                try:
                    if text.startswith("/"):
                        self.renderer.echo(text, PROMPT, CONTINUATION)
                        await self.run_command(text)
                    else:
                        await self.send(text)
                except ExitRepl:
                    break
                except Exception as exc:
                    self.renderer.error(f"Error: {exc}")
                while self._foreground_task is not None or self.queue or self._interactions:
                    while self._interactions:
                        interaction = self._interactions.popleft()
                        view = interaction.view
                        self.renderer.info(escape(str(interaction.payload.get("prompt") or "")))
                        self.renderer.warn(
                            "  Input is not a terminal, so this cannot be answered. "
                            "Cancelling the request."
                        )
                        with contextlib.suppress(MashHostClientError):
                            await asyncio.to_thread(
                                self.client.cancel_event,
                                self.context.session_id,
                                str(view.event_id),
                            )
                    await asyncio.sleep(0.02)
        finally:
            await self._shutdown()

    async def run_async(self) -> None:
        """Run the REPL until the user leaves."""
        if self._piped():
            await self._run_piped()
            return
        with patch_stdout(raw=True):
            # The ``@`` menu lists the host's agents; read them in the background.
            self._spawn(self._preload_agents())
            self._banner()
            if self._resumed:
                await self._replay()
                await self._refresh_session_tokens()
            self._spawn(self._refresh_workflows())
            self._watch_session()
            try:
                while True:
                    if self._interactions:
                        try:
                            await self._answer_next()
                        except EOFError:
                            break
                        continue
                    try:
                        text = await self._read()
                    except (EOFError, KeyboardInterrupt):
                        break
                    if not text:
                        continue
                    self._exit_armed_at = None
                    try:
                        if text.startswith("/"):
                            self.renderer.echo(text, PROMPT, CONTINUATION)
                            await self.run_command(text)
                        else:
                            await self.send(text)
                    except ExitRepl:
                        break
                    except Exception as exc:
                        self.renderer.error(f"Error: {exc}")
            finally:
                await self._shutdown()

    async def _preload_agents(self) -> None:
        # A host that can't be read now is read again when a message names an agent.
        with contextlib.suppress(MashHostClientError):
            await asyncio.to_thread(self.host_agents)

    async def _shutdown(self) -> None:
        view = self.foreground
        if view is not None and not view.ended and self._foreground_task is not None:
            self.renderer.muted(
                escape(f"[{view.request_id[:8]}] is still running on the host.")
            )
        tasks = [self._foreground_task, self._watch_task, *self._side_tasks]
        tasks = [task for task in tasks if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.renderer.muted("Bye.")

    def run(self) -> None:
        """Run the REPL on a new event loop."""
        try:
            asyncio.run(self.run_async())
        except KeyboardInterrupt:
            pass

