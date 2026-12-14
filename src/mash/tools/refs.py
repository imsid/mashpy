"""Argument references: tool arguments the runtime fills in from the sandbox.

A top-level tool argument that is exactly one of these objects is replaced by
the value it names before the step is recorded, so the approval, the tool and
a recovered request all see the value, and the model never types it:

- ``{"$worklist": {"name", "prefix", "limit"?, "offset"?}}``: the current
  values of a worklist whose keys start with ``prefix``, sorted by key
  (``worklist.worklist_values``).
- ``{"$file": "<path>"}``: a file in the agent's sandbox folder. A ``.json``
  file becomes its parsed value; a ``.jsonl`` file becomes the list of its
  lines' values, blank lines skipped. Other files are refused: an argument
  takes JSON, and a file of text can go in a ``.json`` string.

``fill_refs`` raises ``RefError`` when a reference is malformed or names
nothing; the engine turns that into an error result for the call.
"""

from __future__ import annotations

import json
from typing import Any, Dict

from mash.logging.trace_context import get_request_id

from .sandbox import read_sandbox_file
from .worklist import WORKLIST_REF, WorklistError, worklist_values

FILE_REF = "$file"
_REF_KEYS = (WORKLIST_REF, FILE_REF)
# The largest file a $file reference reads: its value is recorded on chat.end.
FILE_REF_MAX_BYTES = 4 * 1024 * 1024


class RefError(Exception):
    """A reference could not be filled in; the message says why."""


def _ref_kind(value: Any) -> str | None:
    if isinstance(value, dict) and len(value) == 1:
        (key,) = value
        if key in _REF_KEYS:
            return key
    return None


def has_refs(arguments: Any) -> bool:
    """Whether any top-level argument is a reference."""
    return isinstance(arguments, dict) and any(
        _ref_kind(value) is not None for value in arguments.values()
    )


async def fill_refs(
    *, host_api_url: str, token: str, arguments: Dict[str, Any]
) -> Dict[str, Any]:
    """``arguments`` with each reference replaced by the value it names."""
    filled = dict(arguments)
    for argument, value in arguments.items():
        kind = _ref_kind(value)
        if kind is None:
            continue
        try:
            if kind == WORKLIST_REF:
                filled[argument] = await worklist_values(
                    host_api_url=host_api_url, token=token, ref=value[WORKLIST_REF]
                )
            else:
                filled[argument] = await _file_value(
                    host_api_url=host_api_url, token=token, path=value[FILE_REF]
                )
        except (RefError, WorklistError) as exc:
            raise RefError(f"{argument}: {exc}") from None
    return filled


async def _file_value(*, host_api_url: str, token: str, path: Any) -> Any:
    if not isinstance(path, str) or not path.strip():
        raise RefError(f"{FILE_REF} must be a path in your sandbox folder")
    path = path.strip()
    if not path.endswith((".json", ".jsonl")):
        raise RefError(f"{FILE_REF} reads .json or .jsonl files; {path} is neither")
    request_id = get_request_id()
    if not request_id:
        raise RefError(f"{FILE_REF} references are filled only within a request")
    try:
        data = await read_sandbox_file(
            host_api_url=host_api_url,
            token=token,
            request_id=request_id,
            path=path,
            max_bytes=FILE_REF_MAX_BYTES,
        )
    except RuntimeError as exc:
        raise RefError(f"cannot read {path}: {exc}") from None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise RefError(f"{path} is not UTF-8 text") from None
    if path.endswith(".json"):
        try:
            return json.loads(text)
        except ValueError as exc:
            raise RefError(f"{path} is not valid JSON: {exc}") from None
    values = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            values.append(json.loads(line))
        except ValueError as exc:
            raise RefError(f"{path} line {number} is not valid JSON: {exc}") from None
    return values


__all__ = ["FILE_REF", "FILE_REF_MAX_BYTES", "RefError", "fill_refs", "has_refs"]
