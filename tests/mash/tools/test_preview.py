"""One line per tool call: the default, a tool's own, and the registry's choice."""

from __future__ import annotations

from typing import Any

from mash.tools.base import FunctionTool, ToolResult
from mash.tools.preview import default_preview
from mash.tools.registry import ToolRegistry
from mash.tools.sandbox import RunCodeTool


async def _noop(args: dict[str, Any]) -> ToolResult:
    return ToolResult.success("ok")


def _tool(name: str, preview: Any = None) -> FunctionTool:
    return FunctionTool(name, "d", {"type": "object"}, _noop, preview=preview)


def test_the_default_shows_lists_and_objects_by_size() -> None:
    rows = [{"id": n, "category": "Commute"} for n in range(100)]
    assert default_preview("save", {"decisions": rows, "note": {"a": 1}}) == (
        "save(decisions=[100 items], note={…})"
    )
    assert default_preview("save", {"ids": ["t1"]}) == "save(ids=[1 item])"
    assert default_preview("save", {"n": 7, "text": "x" * 50, "z": 1}) == (
        f"save(n=7, text={'x' * 37}..., +1 more)"
    )
    assert default_preview("ping", {}) == "ping"


def test_the_registry_uses_the_tools_own_line_on_one_line() -> None:
    registry = ToolRegistry()
    registry.register(_tool("save", lambda args: f"{len(args['rows'])} rows:\nTravel → Commute"))
    assert registry.preview("save", {"rows": [1, 2, 3]}) == "3 rows: Travel → Commute"
    long = _tool("long", lambda args: "y" * 500)
    registry.register(long)
    assert len(registry.preview("long", {})) == 200


def test_the_registry_falls_back_to_the_default() -> None:
    registry = ToolRegistry()
    registry.register(_tool("plain"))
    registry.register(_tool("broken", lambda args: args["missing"]))
    registry.register(_tool("empty", lambda args: ""))
    for name in ("plain", "broken", "empty"):
        assert registry.preview(name, {"q": "x"}) == f"{name}(q=x)"
    assert registry.preview("unknown", {"q": "x"}) == "unknown(q=x)"


def test_run_code_previews_its_first_line() -> None:
    tool = RunCodeTool.__new__(RunCodeTool)
    assert tool.preview({"language": "shell", "code": "ls -la\npwd"}) == "$ ls -la ..."
    assert tool.preview({"language": "python", "code": "print(1)"}) == "python: print(1)"
