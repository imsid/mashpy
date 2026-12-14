"""One line for a tool call: what the CLI, an approval and a trace show.

A tool may define ``preview(args) -> str``: its own line for a call, from the
arguments after references are filled in (``refs.py``), such as "348 rows:
Travel → Commute". ``ToolRegistry.preview`` uses it, and ``default_preview``
when the tool has none or it fails or returns nothing. The engine stamps the
line on the call in ``chat.end`` and ``execute_tool.start``, and the approval
prompt names it, so every client shows the same line.
"""

from __future__ import annotations

from typing import Any, Mapping

# The longest line a tool's own preview may give.
PREVIEW_MAX_CHARS = 200


def default_preview(tool_name: str, tool_args: Mapping[str, Any]) -> str:
    """The tool's name and its first two arguments, each a few characters."""
    if not tool_args:
        return tool_name
    args_preview = [
        f"{key}={_argument_preview(value)}" for key, value in list(tool_args.items())[:2]
    ]
    if len(tool_args) > 2:
        args_preview.append(f"+{len(tool_args) - 2} more")
    return f"{tool_name}({', '.join(args_preview)})"


def one_line(text: Any, width: int = PREVIEW_MAX_CHARS) -> str:
    """``text`` on one line, at most ``width`` characters."""
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= width else flat[: max(0, width - 1)] + "…"


def _argument_preview(value: Any) -> str:
    """An argument in a few characters: a list as its length, an object as
    ``{…}``, anything else as its text clipped to 40 characters."""
    if isinstance(value, (list, tuple)):
        return f"[{len(value)} item{'' if len(value) == 1 else 's'}]"
    if isinstance(value, dict):
        return "{…}"
    text = str(value)
    return text if len(text) <= 40 else text[:37] + "..."


__all__ = ["PREVIEW_MAX_CHARS", "default_preview", "one_line"]
