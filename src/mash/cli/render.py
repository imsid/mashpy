"""Terminal output for the CLI.

Two libraries draw, each in its own place. ``rich`` formats finished output
(answers, tool lines, tables), which scrolls up as ordinary terminal text.
``prompt_toolkit`` draws everything below the last finished line: the live
rows of running requests, the input, and the status bar. The functions here
that return formatted text (``live_rows``, ``status_bar``) feed
``prompt_toolkit``; the rest print through a ``rich`` console.
"""

from __future__ import annotations

import asyncio
import io
import re
import sys
from collections.abc import Callable, Mapping
from typing import Any, List, Optional, Protocol

from markdown_it import MarkdownIt
from markdown_it.rules_block import StateBlock, list_block
from prompt_toolkit.application import get_app_or_none
from prompt_toolkit.application.run_in_terminal import in_terminal
from rich import box
from rich.cells import cell_len
from rich.console import Console, ConsoleOptions, RenderResult
from rich.markdown import CodeBlock, Heading, Markdown
from rich.markup import escape
from rich.segment import Segment
from rich.table import Table
from rich.text import Text as RichText
from rich.theme import Theme

from mash.tools.preview import default_preview

from .views import (
    AgentEnd,
    CANCELLED,
    COMPLETED,
    FAILED,
    WAITING,
    Output,
    RequestView,
    Routed,
    Step,
    Text,
    Tool,
    ToolCall,
)

# One palette for both libraries: rich styles, and prompt_toolkit classes for
# the live rows and status bar. Everything prints in the terminal's own
# color: no hues and no dimming, only weight where a line needs it.
DEFAULT_THEME: dict[str, str] = {
    "info": "bold",
    "warn": "bold",
    "error": "bold",
    "muted": "none",
    "accent": "none",
    "ok": "none",
    "agent": "none",
}

SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
# The input box's top and bottom edges are lines of this.
RULE = "─"
OK_MARK = "✓"
ERROR_MARK = "✗"
CANCEL_MARK = "–"


# Answers print in one color, the terminal's own: Rich's Markdown defaults
# (black inline-code background, magenta headings and quotes, cyan tables and
# links) and syntax-highlighted code made a streamed answer change color from
# block to block. Structure shows through weight and slant only.
MARKDOWN_THEME: dict[str, str] = {
    "markdown.code": "bold",
    "markdown.code_block": "none",
    "markdown.block_quote": "italic",
    "markdown.list": "none",
    "markdown.item.bullet": "none",
    "markdown.item.number": "none",
    "markdown.hr": "none",
    "markdown.h1": "bold underline",
    "markdown.h1.border": "none",
    "markdown.h2": "bold",
    "markdown.h3": "bold",
    "markdown.h4": "bold italic",
    "markdown.h5": "italic",
    "markdown.h6": "italic",
    "markdown.link": "underline",
    "markdown.link_url": "none",
    "markdown.table.border": "none",
    "markdown.table.header": "bold",
}


def rich_theme(theme: Mapping[str, str] | None = None) -> Theme:
    return Theme({**MARKDOWN_THEME, **DEFAULT_THEME, **dict(theme or {})})


# Terminals that support it hold the screen while these bracket a redraw, so
# erasing the live area, printing above it and drawing it again shows as one
# frame. Others ignore them.
# An OSC sequence, such as a terminal hyperlink's start or end.
_OSC = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")

SYNC_BEGIN = "\x1b[?2026h"
SYNC_END = "\x1b[?2026l"


class TerminalFile(io.TextIOBase):
    """The console's file: text goes above the live area, at once.

    ``patch_stdout`` batches writes on a thread and prints them up to 200ms
    later, while the live area redraws right away: a finished paragraph left
    the live area before it showed up above, and the screen jumped. Here the
    writes made before the next redraw are printed together: the live area is
    erased, the text printed and the live area drawn again, in one frame.
    """

    def __init__(self) -> None:
        super().__init__()
        self._pending: list[str] = []
        self._scheduled = False

    def isatty(self) -> bool:
        stream = sys.__stdout__
        return bool(stream is not None and stream.isatty())

    def fileno(self) -> int:
        stream = sys.__stdout__
        if stream is None:
            raise OSError("no terminal")
        return stream.fileno()

    @property
    def encoding(self) -> str:  # type: ignore[override]
        return getattr(sys.__stdout__, "encoding", None) or "utf-8"

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        if not text:
            return 0
        app = get_app_or_none()
        loop = getattr(app, "loop", None)
        if app is None or not app.is_running or loop is None or app.is_done:
            sys.stdout.write(text)
            sys.stdout.flush()
            return len(text)
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if current is loop:
            self._queue(app, text)
        else:
            loop.call_soon_threadsafe(self._queue, app, text)
        return len(text)

    def flush(self) -> None:
        return None

    def _queue(self, app: Any, text: str) -> None:
        self._pending.append(text)
        if not self._scheduled:
            # Created now, so it runs before the redraw this write's caller
            # asks for next.
            self._scheduled = True
            app.loop.create_task(self._emit(app))

    def _take(self) -> str:
        text = "".join(self._pending)
        self._pending.clear()
        self._scheduled = False
        return text

    async def _emit(self, app: Any) -> None:
        output = app.output
        output.write_raw(SYNC_BEGIN)
        try:
            async with in_terminal():
                # prompt_toolkit turns autowrap off while it draws; long
                # lines printed here (links) wrap like ordinary output.
                output.enable_autowrap()
                output.write_raw(self._take())
                output.flush()
        finally:
            if self._scheduled:
                # Cancelled before printing: print what waited, as is.
                sys.stdout.write(self._take())
                sys.stdout.flush()
            output.write_raw(SYNC_END)
            output.flush()


def prompt_style_rules(theme: Mapping[str, str] | None = None) -> dict[str, str]:
    """The palette as prompt_toolkit style rules for the live area."""
    palette = {**DEFAULT_THEME, **dict(theme or {})}

    def ptk(style: str) -> str:
        # rich's "none" and "dim" have no prompt_toolkit word: leave them out.
        return " ".join(word for word in style.split() if word not in ("none", "dim"))

    return {
        "prompt": ptk(f"bold {palette['accent']}"),
        "live.spinner": ptk(palette["accent"]),
        "live.agent": ptk(palette["agent"]),
        "live.ok": ptk(palette["ok"]),
        "live.error": ptk(palette["error"]),
        "live.warn": ptk(palette["warn"]),
        "live.muted": ptk(palette["muted"]),
        "ask.checked": ptk(f"bold {palette['accent']}"),
        "ask.number": ptk(palette["muted"]),
        "ask.hint": ptk(palette["muted"]),
        "input.rule": ptk(palette["muted"]),
        # The rows under the box. "noinherit" drops prompt_toolkit's own
        # "menu" style, white on a gray background.
        "menu.word": "noinherit " + ptk(palette["accent"]),
        "menu.current": "noinherit reverse",
        "menu.meta": "noinherit " + ptk(palette["muted"]),
        # History suggestions after the cursor: prompt_toolkit draws them gray.
        "auto-suggestion": "noinherit fg:default",
        # The bar is plain text on the terminal's own background.
        "bottom-toolbar": "noreverse " + ptk(palette["muted"]),
        "bottom-toolbar.text": "noreverse " + ptk(palette["muted"]),
    }


def fmt_tokens(count: int) -> str:
    """``950``, ``4.1k``, ``18k``, ``1.2M``, each rounded to the nearest."""
    if count < 1000:
        return str(count)
    if count < 9950:
        return f"{count / 1000:.1f}k"
    if count < 999_500:
        return f"{round(count / 1000)}k"
    return f"{count / 1_000_000:.1f}M"


def fmt_seconds(seconds: float) -> str:
    """``0.8s``, ``12s``, ``1m05s``."""
    if seconds < 10:
        return f"{seconds:.1f}s"
    if seconds < 60:
        return f"{int(seconds)}s"
    minutes, rest = divmod(int(seconds), 60)
    return f"{minutes}m{rest:02d}s"


def clip(text: str, width: int) -> str:
    """``text`` on one line, at most ``width`` characters."""
    flat = " ".join(str(text or "").split())
    if width <= 0:
        return ""
    return flat if len(flat) <= width else flat[: max(0, width - 1)] + "…"


def tool_display(call: ToolCall) -> str:
    """One line for a tool call: the preview the engine stamped on it, or the
    default for a call that has none."""
    return call.preview or default_preview(call.name, call.arguments)


class _PlainCodeBlock(CodeBlock):
    """A code block in the terminal's own color, with no highlighting,
    padding or background, so it reads like the text around it and copied
    code is clean."""

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        code = str(self.text).rstrip()
        text = RichText(code)
        # A line longer than the width continues on the next line, cut at the
        # width: cropped, the printed code would miss what did not fit, and
        # wrapped at words, it would lose the spaces where it broke.
        width = max(1, options.max_width)
        lines = []
        for line in text.split("\n", allow_blank=True):
            if len(line) > width:
                lines.extend(line.divide(range(width, len(line), width)))
            else:
                lines.append(line)
        folded = RichText("\n").join(lines)
        folded.no_wrap = True
        yield folded


class _LeftHeading(Heading):
    """A heading on the left, in its style: no centered or boxed titles."""

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        text = self.text.copy()
        text.justify = "left"
        yield text


# A list item's number and text; three digits or more may be a year that ends
# a sentence.
_NUMBERED = re.compile(r"\d{1,2}[.)][ \t]+\S")


def _list(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    """CommonMark's lists, except that a list right under a line of text may
    start at any number.

    Models number on across groups (``**Shared**`` then ``2. ...``).
    CommonMark takes only ``1.`` there, and the items ran into the label.
    """
    if (
        silent
        and state.parentType == "paragraph"
        and state.sCount[start] >= state.blkIndent
        and not state.is_code_block(start)
        and _NUMBERED.match(state.src, state.bMarks[start] + state.tShift[start])
    ):
        return True
    return list_block(state, start, end, silent)


def _parser() -> MarkdownIt:
    """Rich's Markdown parser, with the list rule above."""
    parser = MarkdownIt().enable("strikethrough").enable("table")
    parser.block.ruler.at("list", _list, {"alt": ["paragraph", "reference", "blockquote"]})
    return parser


class AnswerMarkdown(Markdown):
    """Markdown as the CLI prints answers: one color, the terminal's own, with
    plain code blocks, left-aligned headings and lists that may start at any
    number."""

    def __init__(self, markup: str) -> None:
        super().__init__("")
        self.markup = markup
        self.parsed = _parser().parse(markup)

    elements = {
        **Markdown.elements,
        "fence": _PlainCodeBlock,
        "code_block": _PlainCodeBlock,
        "heading_open": _LeftHeading,
    }


def _rstrip_line(line: list[Segment]) -> list[Segment]:
    """A rendered line without the spaces Rich pads it with to the width."""
    segments = list(line)
    while segments:
        last = segments[-1]
        if last.control:
            break
        text = last.text.rstrip(" ")
        if text:
            segments[-1] = Segment(text, last.style)
            break
        segments.pop()
    return segments


class Trimmed:
    """A renderable printed without trailing spaces or blank lines around it.

    Rich pads each line to the console width and ends lists, quotes and
    tables with a blank line. Printed as is, copied text carries the padding
    and blocks printed one by one get uneven gaps; the renderer adds the gaps
    between blocks itself.
    """

    def __init__(self, renderable: Any) -> None:
        self.renderable = renderable

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        lines = [
            _rstrip_line(line)
            for line in console.render_lines(self.renderable, options, pad=False)
        ]
        while lines and not "".join(segment.text for segment in lines[0]).strip():
            lines.pop(0)
        while lines and not "".join(segment.text for segment in lines[-1]).strip():
            lines.pop()
        for line in lines:
            yield from line
            yield Segment.line()


class Renderer(Protocol):
    """Protocol for renderers."""

    def info(self, text: str) -> None:
        """Render informational text."""
        ...

    def link(self, text: str) -> None:
        """Render a line holding a link, never broken across lines."""
        ...

    def section(self, text: str, style: str = "info") -> None:
        """A line that starts a new part of the output, after a blank line."""
        if self._last not in (None, "blank"):
            self._console.print()
        self._console.print(text, style=style)
        self._last = "line"

    def warn(self, text: str) -> None:
        """Render warning text."""
        ...

    def error(self, text: str) -> None:
        """Render error text."""
        ...

    def markdown(self, text: str) -> None:
        """Render Markdown-formatted text."""
        ...

    def table(
        self,
        headers: List[str],
        rows: List[List[str]],
        *,
        numeric: int = 0,
        footer: Optional[List[str]] = None,
    ) -> None:
        """Render a table; the last ``numeric`` columns are right-aligned
        numbers, and ``footer`` is a totals row under a rule."""
        ...

    def clear(self, *, scrollback: bool = False) -> None:
        """Clear the terminal screen, and with ``scrollback`` its scrollback."""
        ...


# SIMPLE_HEAD with a rule over the footer too.
_SIMPLE_HEAD_FOOT = box.Box("    \n    \n ── \n    \n    \n ── \n    \n    \n")


class RichRenderer:
    """Rich-based renderer for formatted CLI output."""

    def __init__(
        self,
        console: Optional[Console] = None,
        *,
        theme: Mapping[str, str] | None = None,
    ) -> None:
        self._console = console or Console(
            file=TerminalFile(), theme=rich_theme(theme), highlight=False
        )
        # What was printed last, for the blank lines between blocks: None,
        # "blank", "line" (one-line output), "markdown", or "echo" (the
        # user's message, which everything after it is set apart from).
        self._last: str | None = None

    @property
    def console(self) -> Console:
        """Get the underlying Rich console."""
        return self._console

    def _gap(self, kind: str) -> bool:
        """Whether a blank line goes before output of ``kind``."""
        last = self._last
        if last in (None, "blank"):
            return False
        if last in ("echo", "markdown"):
            return True
        return kind == "markdown"

    def _emit(self, kind: str, *args: Any, **kwargs: Any) -> None:
        if self._gap(kind):
            self._console.print()
        self._console.print(*args, **kwargs)
        self._last = kind

    def info(self, text: str) -> None:
        """Render informational text."""
        self._emit("line", text, style="info")

    def muted(self, text: str) -> None:
        """Render secondary text."""
        self._emit("line", text, style="muted", highlight=False)

    def link(self, text: str) -> None:
        """Render a line holding a link, never broken across lines."""
        # Rich breaks long lines with real newlines, which breaks a URL for
        # anyone copying it; soft wrapping leaves the wrapping to the terminal.
        self._emit("line", text, style="info", soft_wrap=True)

    def section(self, text: str, style: str = "info") -> None:
        """A line that starts a new part of the output, after a blank line."""
        if self._last not in (None, "blank"):
            self._console.print()
        self._console.print(text, style=style, highlight=False)
        self._last = "line"

    def warn(self, text: str) -> None:
        """Render warning text."""
        self._emit("line", text, style="warn")

    def error(self, text: str) -> None:
        """Render error text."""
        self._emit("line", text, style="error")

    def echo(self, text: str, prompt: str, continuation: str) -> None:
        """The user's message as sent, under the prompt mark."""
        lines = text.split("\n")
        rendered = RichText(prompt, style="accent bold")
        rendered.append(lines[0])
        for line in lines[1:]:
            rendered.append("\n" + continuation + line)
        if self._last not in (None, "blank"):
            self._console.print()
        self._console.print(rendered, soft_wrap=True, highlight=False)
        self._last = "echo"

    def report(self, text: str) -> None:
        """A workflow report's first line, where the user's message would be."""
        if self._last not in (None, "blank"):
            self._console.print()
        self._console.print(
            RichText("● " + text, style="muted"), soft_wrap=True, highlight=False
        )
        self._last = "echo"

    def markdown(self, text: str, *, dim: bool = False) -> None:
        """Render Markdown-formatted text, with nothing drawn around it."""
        if not text.strip():
            return
        self._emit("markdown", Trimmed(AnswerMarkdown(text)), style="italic" if dim else None)

    def gap_before_markdown(self) -> bool:
        """Whether the next Markdown block prints after a blank line."""
        return self._gap("markdown")

    def render_markdown(self, text: str, width: int) -> str:
        """``text`` as it would print, in ANSI codes, for the live area.

        Terminal hyperlinks are left out: prompt_toolkit cannot draw them, so
        a link shows as its text until the block prints.
        """
        with self._console.capture() as capture:
            self._console.print(Trimmed(AnswerMarkdown(text)), width=max(20, width))
        return _OSC.sub("", capture.get())

    def table(
        self,
        headers: List[str],
        rows: List[List[str]],
        *,
        numeric: int = 0,
        footer: Optional[List[str]] = None,
    ) -> None:
        """Render a table: the first column accented, the last one wrapping.

        The last ``numeric`` columns hold numbers: right-aligned and never
        cut. When they leave the text columns between them and the first
        too little room, those columns are left out. ``footer`` is a totals
        row, set off by a rule.
        """
        columns = list(range(len(headers)))
        fixed: list[int] = []
        widths: dict[int, int] = {}
        if numeric:
            first_number = len(headers) - numeric

            def width(index: int) -> int:
                cells = [headers[index], *(row[index] for row in rows)]
                if footer is not None:
                    cells.append(footer[index])
                return max(cell_len(cell) for cell in cells)

            fixed = [0, *range(first_number, len(headers))]
            widths = {i: width(i) for i in fixed}
            # Each column is padded by a space on either side.
            room = self._console.width - sum(widths[i] + 2 for i in fixed)
            middle = [i for i in columns if i not in fixed]
            if middle and room < sum(min(width(i), 8) + 2 for i in middle):
                columns = fixed
        table = Table(
            box=_SIMPLE_HEAD_FOOT if footer is not None else box.SIMPLE_HEAD,
            header_style="bold",
            show_edge=False,
            show_footer=footer is not None,
            footer_style="bold",
        )
        for position, index in enumerate(columns):
            number = index >= len(headers) - numeric
            last = position == len(columns) - 1 and len(columns) > 1 and not number
            table.add_column(
                headers[index],
                footer=footer[index] if footer is not None else "",
                style="accent" if position == 0 else None,
                justify="right" if number else "left",
                # Rich narrows only wrappable columns: in a numeric table,
                # the text columns between the first and the numbers.
                no_wrap=not last and (not numeric or index in fixed),
                overflow="fold" if last else "ellipsis",
                min_width=widths.get(index),
            )
        for row in rows:
            table.add_row(*(row[index] for index in columns))
        self._emit("line", Trimmed(table))

    def clear(self, *, scrollback: bool = False) -> None:
        """Clear the terminal screen; with ``scrollback``, what scrolled off
        it too, so only what prints next is there to scroll back to."""
        self._console.clear()
        if scrollback and self._console.is_terminal:
            self._console.file.write("\x1b[3J")
        self._last = None

    def print(self, *args: Any, **kwargs: Any) -> None:
        """Print to console; with nothing to print, a blank line."""
        if not args:
            if self._last != "blank":
                self._console.print(**kwargs)
            self._last = "blank"
            return
        self._emit("line", *args, **kwargs)


def _mark(view: RequestView) -> tuple[str, str]:
    """(mark, style name) for how a request ended."""
    if view.status == COMPLETED:
        return OK_MARK, "ok"
    if view.status == FAILED:
        return ERROR_MARK, "error"
    return CANCEL_MARK, "muted"


def _error_line(text: str) -> str:
    """The line of an error that says what went wrong.

    A Python traceback says it last; most other errors say it first.
    """
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    if not lines:
        return ""
    if lines[0].startswith("Traceback"):
        return lines[-1]
    return lines[0]


def _stats(view: RequestView, now: float) -> str:
    parts = [fmt_seconds(view.elapsed(now))]
    if view.tokens:
        parts.append(fmt_tokens(view.tokens))
    return " · ".join(parts)


class OutputPrinter:
    """Prints each ``Output`` once, as finished lines above the input.

    ``detail`` is read on every call, so the level can change mid-request.
    At the default level a request shows its answer and one line per tool
    call. The detail level adds each model turn's tokens, time and thinking,
    and tool results.
    """

    def __init__(
        self,
        renderer: RichRenderer,
        *,
        detail: Callable[[], bool] = lambda: False,
    ) -> None:
        self._renderer = renderer
        self._detail = detail

    def _print(self, line: str) -> None:
        self._renderer.print(line, soft_wrap=True, highlight=False)

    def print(self, output: Output, now: float) -> None:
        del now
        if isinstance(output, Text):
            self._renderer.markdown(output.markdown)
        elif isinstance(output, Routed):
            self._print(f"  [muted]→ {escape(output.agent_id)}[/muted]")
        elif isinstance(output, AgentEnd):
            if output.markdown:
                self._renderer.markdown(output.markdown)
            if output.error:
                self._renderer.error(f"✗ {output.agent_id}: {output.error}")
        elif isinstance(output, Step):
            self._step(output)
        elif isinstance(output, Tool):
            self._tool(output)

    def _step(self, step: Step) -> None:
        if self._detail():
            tokens = f"{fmt_tokens(step.input_tokens)} in / {fmt_tokens(step.output_tokens)} out"
            if step.reasoning_tokens:
                tokens += f" / {fmt_tokens(step.reasoning_tokens)} reasoning"
            what = ", ".join(step.tool_names) if step.tool_names else step.action
            self._print(
                f"  [muted]step {step.number} · {escape(what)} · "
                f"{tokens} · {fmt_seconds(step.duration_ms / 1000)}[/muted]"
            )
            if step.thinking:
                grid = Table.grid(padding=(0, 0))
                grid.add_column(no_wrap=True)
                grid.add_column()
                grid.add_row("    ", RichText(step.thinking, style="italic"))
                self._renderer.print(grid)
        if step.preamble:
            self._renderer.markdown(step.preamble)

    def _tool(self, tool: Tool) -> None:
        call = tool.call
        line = escape(tool_display(call))
        seconds = (call.duration_ms or 0) / 1000
        timing = f" [muted]{fmt_seconds(seconds)}[/muted]" if seconds >= 1 else ""
        prefix = "  "
        if call.is_error:
            reason = escape(clip(_error_line(call.result), 160))
            self._print(f"{prefix}[error]{ERROR_MARK}[/error] {line}{timing}")
            if reason:
                self._print(f"{prefix}  [muted]{reason}[/muted]")
            return
        self._print(f"{prefix}[ok]{OK_MARK}[/ok] {line}{timing}")
        if self._detail() and call.result.strip():
            self._print(f"{prefix}  [muted]{escape(clip(call.result, 200))}[/muted]")

    def summary(self, view: RequestView, now: float) -> None:
        """The detail level's closing line: steps, tools, tokens and time."""
        if not self._detail():
            return
        steps = f"{view.steps} step" + ("" if view.steps == 1 else "s")
        tools = f"{view.tool_count} tool" + ("" if view.tool_count == 1 else "s")
        self._print(
            f"  [muted]{steps} · {tools} · {fmt_tokens(view.tokens)} tokens · "
            f"{fmt_seconds(view.elapsed(now))}[/muted]"
        )


# Formatted text for prompt_toolkit: (style, text) pairs.
Fragments = list[tuple[str, str]]


def _activity(view: RequestView) -> str:
    """What a running request is doing, in a few words, after the agent
    doing it once the companion has passed the message on."""
    if view.status == WAITING:
        activity = "waiting on you"
    elif (tool := view.current_tool()) is not None:
        activity = tool_display(tool)
    elif view.phase in ("answering", "starting", "finishing"):
        activity = view.phase
    else:
        activity = "thinking"
    return f"{view.routed_agent} · {activity}" if view.routed_agent else activity


def _row(
    view: RequestView,
    now: float,
    width: int,
) -> Fragments:
    """One live row: spinner or mark, activity, time and tokens."""
    stats = _stats(view, now)
    fragments: Fragments = []
    used = 0
    if view.ended:
        mark, style = _mark(view)
        fragments.append((f"class:live.{style}", mark + " "))
        activity = f"{view.tool_count} tool" + ("" if view.tool_count == 1 else "s")
        if view.status == FAILED:
            activity = f"failed: {view.error or ''}"
        elif view.status == CANCELLED:
            activity = "cancelled"
    else:
        style = "live.warn" if view.status == WAITING else "live.spinner"
        fragments.append((f"class:{style}", SPINNER[int(now * 10) % len(SPINNER)] + " "))
        activity = _activity(view)
    used += 2
    room = max(8, width - used - len(stats) - 3)
    fragments.append(("", clip(activity, room)))
    fragments.append(("class:live.muted", f"  {stats}"))
    fragments.append(("", "\n"))
    return fragments


def live_rows(
    view: RequestView | None,
    now: float,
    width: int,
    *,
    queued: list[str] | None = None,
) -> Fragments:
    """The live area above the input: the running request and the queue.

    Empty when nothing runs and nothing is queued. Rows are clipped to
    ``width`` so each stays on one line and redraws in place.
    """
    fragments: Fragments = []
    if view is not None and not view.ended:
        fragments.extend(_row(view, now, width))
    for message in queued or []:
        fragments.append(("class:live.muted", f"  queued: {clip(message, width - 12)}\n"))
    return fragments


def rule(width: int) -> Fragments:
    """One line across the terminal: the input box's top or bottom edge."""
    return [("class:input.rule", RULE * max(1, width))]


def status_bar(parts: list[str], width: int) -> Fragments:
    """The bar under the input: the parts that fit, joined with dots."""
    kept: list[str] = []
    for part in parts:
        if not part:
            continue
        if len(" · ".join(kept + [part])) > width - 2:
            break
        kept.append(part)
    return [("class:bottom-toolbar.text", " " + " · ".join(kept))]
