"""The REPL's input line: a prompt_toolkit session and the little Mash adds to it.

prompt_toolkit provides the editing: multi-line text, Up/Down inside it and
into history, Shift+arrow selection, the kill ring (Ctrl-W, Ctrl-K, Ctrl-U,
Ctrl-Y), undo, history suggestions, bracketed paste and Ctrl-X Ctrl-E to edit
in ``$EDITOR``. This module sets those up and adds five things: Enter submits
while Alt+Enter, Ctrl-J and ``\\`` Enter add a line; a long paste shows as a
placeholder; cut text reaches the system clipboard; ``/`` opens the command
menu; and ``@`` at the start of a message opens the menu of the host's agents.

The menus are not prompt_toolkit's floating menu, which needs rows reserved
under the input: ``menu_rows`` draws the open menu as lines, which the REPL
shows under the input box in place of its status bar.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

from prompt_toolkit import PromptSession
from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
from prompt_toolkit.clipboard import Clipboard, ClipboardData, InMemoryClipboard
from prompt_toolkit.completion import CompleteEvent, Completer, Completion, FuzzyCompleter
from prompt_toolkit.document import Document
from prompt_toolkit.filters import has_focus
from prompt_toolkit.enums import DEFAULT_BUFFER
from prompt_toolkit.history import FileHistory, History, InMemoryHistory
from prompt_toolkit.key_binding import (
    KeyBindings,
    KeyBindingsBase,
    KeyPressEvent,
    merge_key_bindings,
)
from prompt_toolkit.keys import Keys
from prompt_toolkit.filters import to_filter
from prompt_toolkit.layout import BufferControl, FloatContainer, Window, walk
from prompt_toolkit.layout.menus import CompletionsMenu, MultiColumnCompletionsMenu

PROMPT = "› "
CONTINUATION = "  "

# A paste with more lines than this shows as a placeholder in the input.
PASTE_COLLAPSE_LINES = 20
# An open menu shows at most this many entries, the highlighted one among them.
MENU_ROWS = 8
# A menu entry's word is padded to the longest shown, up to this many columns.
MENU_WORD_WIDTH = 24

# One entry of the command menu: the word to insert and its description.
MenuEntry = tuple[str, str]
# The menu for a command's argument: (command name, the arguments typed before
# the one being completed) -> entries. An unknown command returns nothing.
ArgumentMenu = Callable[[str, Sequence[str]], Iterable[MenuEntry]]


def history_path(app_name: str) -> Path:
    """``~/.mash/history/<app>``: one history file per app, outside the project."""
    slug = "".join(ch.lower() if ch.isalnum() else "_" for ch in app_name).strip("_")
    return Path.home() / ".mash" / "history" / (slug or "mash")


class PasteStore:
    """Long pastes, kept out of the input line until the message is sent.

    ``collapse`` returns what to insert: the text itself, or for a paste over
    ``PASTE_COLLAPSE_LINES`` lines a placeholder such as
    ``[pasted 84 lines #1]``. ``expand`` puts the pasted text back in place of
    each placeholder still in the message. A placeholder the user edited no
    longer matches and stays as typed.
    """

    def __init__(self) -> None:
        self._pastes: dict[str, str] = {}
        self._count = 0

    def collapse(self, text: str) -> str:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        lines = text.count("\n") + 1
        if lines <= PASTE_COLLAPSE_LINES:
            return text
        self._count += 1
        placeholder = f"[pasted {lines} lines #{self._count}]"
        self._pastes[placeholder] = text
        return placeholder

    def expand(self, text: str) -> str:
        for placeholder, pasted in self._pastes.items():
            text = text.replace(placeholder, pasted)
        self._pastes.clear()
        return text


class SystemClipboard(Clipboard):
    """prompt_toolkit's pyperclip clipboard, or its in-memory one without it.

    Cut and copied text goes to the system clipboard through pyperclip. Where
    pyperclip is missing or finds no clipboard mechanism (a bare Linux
    console, an SSH session), the kill ring still works inside the input.
    """

    def __init__(self) -> None:
        self._memory = InMemoryClipboard()
        self._system: Clipboard | None
        try:
            from prompt_toolkit.clipboard.pyperclip import PyperclipClipboard

            self._system = PyperclipClipboard()
        except ImportError:
            self._system = None

    @property
    def system(self) -> bool:
        """Whether text set here reaches the system clipboard."""
        return self._system is not None

    def set_data(self, data: ClipboardData) -> None:
        self._memory.set_data(data)
        if self._system is not None:
            try:
                self._system.set_data(data)
            except Exception:
                # pyperclip raises when no copy mechanism exists.
                self._system = None

    def get_data(self) -> ClipboardData:
        if self._system is not None:
            try:
                return self._system.get_data()
            except Exception:
                self._system = None
        return self._memory.get_data()


class _MenuCompleter(Completer):
    """Offers every entry for the word being typed; FuzzyCompleter filters them.

    FuzzyCompleter calls this with the word under the cursor removed, so the
    text it sees says which menu applies: ``/`` alone is the command menu,
    ``/name arg ... `` is that command's argument menu, and ``@`` alone is the
    agent menu.
    """

    def __init__(
        self,
        commands: Callable[[], Iterable[MenuEntry]],
        arguments: ArgumentMenu | None,
        agents: Callable[[], Iterable[MenuEntry]],
    ) -> None:
        self._commands = commands
        self._arguments = arguments
        self._agents = agents

    def get_completions(
        self, document: Document, complete_event: CompleteEvent
    ) -> Iterable[Completion]:
        del complete_event
        text = document.text_before_cursor
        if text == "@":
            for word, description in self._agents():
                yield Completion(word, start_position=0, display_meta=description)
            return
        if "\n" in text or not text.startswith("/"):
            return
        if text == "/":
            entries: Iterable[MenuEntry] = self._commands()
        elif text.endswith(" ") and self._arguments is not None:
            words = text[1:].split()
            entries = self._arguments(words[0], words[1:]) if words else ()
        else:
            return
        for word, description in entries:
            yield Completion(word, start_position=0, display_meta=description)


def menu_completer(
    commands: Callable[[], Iterable[MenuEntry]],
    arguments: ArgumentMenu | None = None,
    agents: Callable[[], Iterable[MenuEntry]] = lambda: (),
) -> Completer:
    """The ``/`` menu (command names, then their arguments) and the ``@`` agent menu."""
    # The word pattern includes "-" and ".", which ids contain.
    return FuzzyCompleter(
        _MenuCompleter(commands, arguments, agents), pattern=r"^([a-zA-Z0-9_.\-]*)"
    )


def menu_rows(buffer: Any, width: int) -> list[tuple[str, str]]:
    """The open menu of ``buffer`` as lines: each entry's word and description,
    the highlighted one marked; empty when no menu is open.

    At most ``MENU_ROWS`` entries show, scrolled to keep the highlighted one in
    view, with a count of the rest.
    """
    state = buffer.complete_state
    if state is None or not state.completions:
        return []
    completions = state.completions
    index = state.complete_index
    start = max(0, (index or 0) - MENU_ROWS + 1)
    shown = completions[start : start + MENU_ROWS]
    word_width = min(max(len(c.display_text) for c in shown), MENU_WORD_WIDTH)
    fragments: list[tuple[str, str]] = []
    for offset, completion in enumerate(shown):
        word = " " + completion.display_text[:word_width].ljust(word_width) + " "
        current = start + offset == index
        fragments.append(("class:menu.current" if current else "class:menu.word", word))
        room = width - len(word) - 2
        meta = completion.display_meta_text
        if meta and room > 3:
            if len(meta) > room:
                meta = meta[: room - 1] + "…"
            fragments.append(("class:menu.meta", " " + meta))
        fragments.append(("", "\n"))
    rest = len(completions) - start - len(shown)
    if rest > 0:
        fragments.append(("class:menu.meta", f" … {rest} more\n"))
    if fragments and fragments[-1][1].endswith("\n"):
        style, text = fragments[-1]
        fragments[-1] = (style, text[:-1])
    return fragments


def fit_input_box(session: PromptSession[Any]) -> None:
    """Keep the input as tall as its text, with no floating menu.

    prompt_toolkit fills the rows under the cursor, giving what is spare to
    the input: the box would stretch to the bottom of the screen. Held to its
    text, the input stays a box and the spare rows fall under the status bar,
    blank. The floating completion menus go: ``menu_rows`` draws the menu.
    """
    for container in walk(session.layout.container):
        if (
            isinstance(container, Window)
            and isinstance(container.content, BufferControl)
            and container.content.buffer is session.default_buffer
        ):
            container.dont_extend_height = to_filter(True)
        if isinstance(container, FloatContainer):
            container.floats = [
                float_
                for float_ in container.floats
                if not isinstance(float_.content, (CompletionsMenu, MultiColumnCompletionsMenu))
            ]


def input_key_bindings(pastes: PasteStore) -> KeyBindings:
    """Enter submits; Alt+Enter, Ctrl-J and ``\\`` Enter add a line; pastes collapse."""
    bindings = KeyBindings()
    in_input = has_focus(DEFAULT_BUFFER)

    @bindings.add("enter", filter=in_input)
    def _submit(event: KeyPressEvent) -> None:
        buffer = event.current_buffer
        if buffer.document.text_before_cursor.endswith("\\"):
            buffer.delete_before_cursor(1)
            buffer.insert_text("\n")
            return
        buffer.validate_and_handle()

    @bindings.add("escape", "enter", filter=in_input)
    @bindings.add("c-j", filter=in_input)
    def _newline(event: KeyPressEvent) -> None:
        event.current_buffer.insert_text("\n")

    @bindings.add(Keys.BracketedPaste, filter=in_input)
    def _paste(event: KeyPressEvent) -> None:
        event.current_buffer.insert_text(pastes.collapse(event.data))

    return bindings


_BLANK = re.compile(r"\s*\Z")


class InputLine:
    """The REPL's input: one ``PromptSession`` and the pastes it holds back."""

    def __init__(
        self,
        *,
        history: History | Path | None = None,
        commands: Callable[[], Iterable[MenuEntry]] = lambda: (),
        arguments: ArgumentMenu | None = None,
        agents: Callable[[], Iterable[MenuEntry]] = lambda: (),
        clipboard: Clipboard | None = None,
        key_bindings: KeyBindingsBase | None = None,
        input: Any = None,
        output: Any = None,
    ) -> None:
        if isinstance(history, Path):
            history.parent.mkdir(parents=True, exist_ok=True)
            history = FileHistory(str(history))
        self.pastes = PasteStore()
        # The caller's bindings come second, so they win over the input's.
        self.key_bindings: KeyBindingsBase = input_key_bindings(self.pastes)
        if key_bindings is not None:
            self.key_bindings = merge_key_bindings([self.key_bindings, key_bindings])
        self.session: PromptSession[str] = PromptSession(
            history=history or InMemoryHistory(),
            multiline=True,
            prompt_continuation=CONTINUATION,
            completer=menu_completer(commands, arguments, agents),
            complete_while_typing=True,
            # No rows are kept free under the input for a floating menu: the
            # REPL draws the menu under the input box.
            reserve_space_for_menu=0,
            auto_suggest=AutoSuggestFromHistory(),
            clipboard=clipboard or SystemClipboard(),
            enable_open_in_editor=True,
            key_bindings=self.key_bindings,
            input=input,
            output=output,
        )
        fit_input_box(self.session)

    def finish(self, text: str | None) -> str:
        """What the user sent: pastes expanded, surrounding blank space removed."""
        if text is None or _BLANK.match(text):
            self.pastes.expand("")
            return ""
        return self.pastes.expand(text).strip()

    def prompt(self, message: Any = PROMPT, **kwargs: Any) -> str:
        """Read one message on the calling thread."""
        return self.finish(self.session.prompt(message, **kwargs))
