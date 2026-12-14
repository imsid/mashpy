"""Worklists: a task's goal, steps and decisions, kept as a key/value log.

A worklist is a folder at ``worklists/<name>/`` in the agent's sandbox folder
with two files: ``manifest.json``, written by ``worklist_create`` from the
request, and ``log.jsonl``, one ``{"key", "value", "updated_ts"}`` line per
write. A key's current value is its last line; a null value removes it. Mash
attaches no meaning to keys or values: the model shapes the log to the job.

The tools run one fixed script (``_SCRIPT``) through the host's sandbox relay
(``/sandbox/exec``), as the agent's user in its folder. The script holds a
``flock`` on ``worklists/<name>/.lock`` while it writes, so puts from two
requests never interleave, and rewrites the log with only its live keys when
it has more than four times as many lines as live keys. Before every call it
deletes the worklists untouched for the agent's retention days.

A tool argument can read from a worklist: ``{"$worklist": {"name", "prefix",
"limit"?, "offset"?}}`` becomes the list of current values whose keys start
with ``prefix``, sorted by key, then cut by ``offset`` and ``limit``
(``fill_worklist_refs``). The runtime fills references in before it records
the model's step, so the approval and the tool see the values.
"""

from __future__ import annotations

import json
import re
import shlex
from typing import Any, Dict, Mapping

import httpx

from mash.logging.trace_context import get_request_id, get_session_id

from .base import ToolResult
from .sandbox import _error_message, _Relay

WORKLIST_TOOL_NAMES = (
    "worklist_create",
    "worklist_put",
    "worklist_get",
    "worklist_list",
    "worklist_remove",
)
WORKLIST_REF = "$worklist"
WORKLISTS_FOLDER = "worklists"
DEFAULT_RETENTION_DAYS = 30
# The line added to the system prompt of a request whose agent has the tools.
WORKLIST_PROMPT = (
    "For long-running or goal-oriented requests, and reviews that span turns, keep a "
    "worklist as your todo list: check worklist_list for one already started, and "
    "record the goal, steps and decisions as you go."
)
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_NAME_ERROR = (
    "name must be 1-100 letters, digits, '.', '_' or '-', starting with a letter or digit"
)
_TIMEOUT = 60
_RELAY_TIMEOUT = 240.0
# The most entries one worklist_get returns when the model sets no limit.
_GET_LIMIT = 100

# Runs in the sandbox as the agent's user, in its folder. The request comes on
# stdin as JSON; the answer goes to stdout as one JSON object, {"error": ...}
# when the call cannot be done.
_SCRIPT = r'''
import datetime, fcntl, json, os, re, shutil, sys

ROOT = "worklists"
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


def done(answer):
    print(json.dumps(answer))
    sys.exit(0)


def now(delta_days=0):
    moment = datetime.datetime.now(datetime.timezone.utc)
    moment -= datetime.timedelta(days=delta_days)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def folder(name):
    if not isinstance(name, str) or not NAME.match(name):
        done({"error": "NAME_ERROR"})
    return os.path.join(ROOT, name)


def manifest(path):
    try:
        with open(os.path.join(path, "manifest.json"), encoding="utf-8") as fh:
            value = json.load(fh)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def existing(name):
    path = folder(name)
    found = manifest(path)
    if found is None:
        done({"error": "no worklist named '%s'" % name})
    return path, found


def write_json(path, value):
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(value, fh)
    os.replace(path + ".tmp", path)


def log_lines(path):
    lines = []
    try:
        with open(os.path.join(path, "log.jsonl"), encoding="utf-8") as fh:
            for raw in fh:
                try:
                    line = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(line, dict) and isinstance(line.get("key"), str):
                    lines.append(line)
    except FileNotFoundError:
        pass
    return lines


def live(lines):
    state = {}
    for line in lines:
        if line.get("value") is None:
            state.pop(line["key"], None)
        else:
            state[line["key"]] = line
    return state


def sweep(days):
    if not days or not os.path.isdir(ROOT):
        return
    cutoff = now(days)
    for name in os.listdir(ROOT):
        path = os.path.join(ROOT, name)
        found = manifest(path)
        if found is not None and str(found.get("updated_ts") or "") < cutoff:
            shutil.rmtree(path, ignore_errors=True)


request = json.load(sys.stdin)
op = request["op"]
sweep(request.get("retention_days"))

if op == "create":
    path = folder(request["name"])
    os.makedirs(ROOT, exist_ok=True)
    try:
        os.mkdir(path)
    except FileExistsError:
        done({"error": "a worklist named '%s' already exists" % request["name"]})
    ts = now()
    record = {"name": request["name"], "goal": request["goal"]}
    record.update(request["fields"])
    record.update({"created_ts": ts, "updated_ts": ts})
    open(os.path.join(path, "log.jsonl"), "a").close()
    write_json(os.path.join(path, "manifest.json"), record)
    done({"manifest": record})

if op == "put":
    path, record = existing(request["name"])
    with open(os.path.join(path, ".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        ts = now()
        log = os.path.join(path, "log.jsonl")
        with open(log, "a", encoding="utf-8") as fh:
            fh.write("".join(
                json.dumps({"key": e["key"], "value": e.get("value"), "updated_ts": ts}) + "\n"
                for e in request["entries"]
            ))
            fh.flush()
            os.fsync(fh.fileno())
        record["updated_ts"] = ts
        write_json(os.path.join(path, "manifest.json"), record)
        lines = log_lines(path)
        state = live(lines)
        if len(lines) >= 100 and len(lines) > 4 * len(state):
            with open(log + ".tmp", "w", encoding="utf-8") as fh:
                fh.write("".join(json.dumps(line) + "\n" for line in state.values()))
            os.replace(log + ".tmp", log)
    done({"live_keys": len(state), "updated_ts": ts})

if op == "get":
    path, _ = existing(request["name"])
    keys = request.get("keys")
    prefix = request.get("prefix")
    state = live(log_lines(path))
    matched = [
        (key, line)
        for key, line in sorted(state.items())
        if (keys is None or key in keys) and (prefix is None or key.startswith(prefix))
    ]
    offset = request.get("offset") or 0
    page = matched[offset:offset + request["limit"]]
    answer = {"total": len(matched)}
    if request.get("keys_only"):
        answer["keys"] = [key for key, _ in page]
    else:
        answer["entries"] = {
            key: {"value": line["value"], "updated_ts": line["updated_ts"]}
            for key, line in page
        }
    if offset + len(page) < len(matched):
        answer["next_offset"] = offset + len(page)
    done(answer)

if op == "list":
    worklists = []
    if os.path.isdir(ROOT):
        for name in sorted(os.listdir(ROOT)):
            path = os.path.join(ROOT, name)
            found = manifest(path)
            if found is None:
                continue
            worklists.append({
                "name": name,
                "goal": found.get("goal"),
                "created_ts": found.get("created_ts"),
                "updated_ts": found.get("updated_ts"),
                "live_keys": len(live(log_lines(path))),
            })
    done({"worklists": worklists})

if op == "remove":
    path, _ = existing(request["name"])
    shutil.rmtree(path)
    done({"removed": request["name"]})

if op == "values":
    path, _ = existing(request["name"])
    prefix = request["prefix"]
    state = live(log_lines(path))
    values = [line["value"] for key, line in sorted(state.items()) if key.startswith(prefix)]
    if not values:
        done({"error": "no key in worklist '%s' starts with '%s'" % (request["name"], prefix)})
    offset = request.get("offset") or 0
    limit = request.get("limit")
    done({"values": values[offset:None if limit is None else offset + limit]})

done({"error": "unknown op '%s'" % op})
'''


class WorklistError(Exception):
    """A worklist call could not be done; the message says why."""


async def _run(relay: _Relay, request: Dict[str, Any]) -> Dict[str, Any]:
    """Run the script in the sandbox with ``request``; its answer, or WorklistError."""
    request_id = get_request_id()
    if not request_id:
        raise WorklistError("worklists are used only within a request")
    try:
        async with httpx.AsyncClient(timeout=_RELAY_TIMEOUT) as client:
            response = await client.post(
                f"{relay.base_url}/exec",
                json={
                    "request_id": request_id,
                    "command": f"python3 -c {shlex.quote(_SCRIPT)}",
                    "stdin": json.dumps(request),
                    "timeout": _TIMEOUT,
                },
                headers=relay.headers,
            )
    except httpx.HTTPError as exc:
        raise WorklistError(f"Error reaching the sandbox: {exc}") from exc
    if response.status_code != 200:
        raise WorklistError(f"Sandbox error: {_error_message(response)}")
    result = response.json()
    output = str(result.get("output") or "").strip()
    if result.get("timed_out") or result.get("exit_code") != 0:
        raise WorklistError(f"The worklist call failed: {output or 'no output'}")
    try:
        answer = json.loads(output.splitlines()[-1])
    except (ValueError, IndexError):
        raise WorklistError(f"The worklist call failed: {output or 'no output'}") from None
    if "error" in answer:
        error = str(answer["error"])
        raise WorklistError(_NAME_ERROR if error == "NAME_ERROR" else error)
    return answer


def _check_name(args: Mapping[str, Any]) -> str:
    name = args.get("name")
    if not isinstance(name, str) or not _NAME.match(name):
        raise WorklistError(_NAME_ERROR)
    return name


def _check_whole_number(label: str, number: Any, *, minimum: int) -> None:
    if number is not None and (
        isinstance(number, bool) or not isinstance(number, int) or number < minimum
    ):
        raise WorklistError(f"{label} must be a whole number of at least {minimum}")


_NAME_PARAM = {
    "type": "string",
    "description": "The worklist's name: letters, digits, '.', '_' or '-'.",
}


class _WorklistTool:
    requires_approval = False
    # Each call holds the worklist's lock in the sandbox; calls run in order.
    parallel_safe = False
    name: str
    description: str
    parameters: Dict[str, Any]

    def __init__(self, relay: _Relay, retention_days: int) -> None:
        self._relay = relay
        self._retention_days = retention_days

    async def _call(self, request: Dict[str, Any]) -> Dict[str, Any]:
        return await _run(self._relay, {**request, "retention_days": self._retention_days})

    async def execute(self, args: Dict[str, Any]) -> ToolResult:
        try:
            return ToolResult.success(json.dumps(await self.run(args), ensure_ascii=False))
        except WorklistError as exc:
            return ToolResult.error(str(exc))

    async def run(self, args: Dict[str, Any]) -> Dict[str, Any]:
        raise NotImplementedError

    def to_llm_format(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.parameters,
        }


class WorklistCreateTool(_WorklistTool):
    name = "worklist_create"
    description = (
        "Start a worklist: a key/value log for one long-running or goal-oriented job, "
        "such as a review that spans turns or a build of many steps. It keeps the goal, "
        "the steps, what is done and what was decided, and later turns and sessions "
        "pick it up with worklist_list. One worklist per job. Fails if the name is taken."
    )
    parameters = {
        "type": "object",
        "properties": {
            "name": _NAME_PARAM,
            "goal": {"type": "string", "description": "One line: what the job is for."},
        },
        "required": ["name", "goal"],
    }

    def __init__(
        self,
        relay: _Relay,
        retention_days: int,
        *,
        agent_id: str,
        app_id: str | None,
        policy_id: str | None,
    ) -> None:
        super().__init__(relay, retention_days)
        self._fields = {"agent_id": agent_id, "app_id": app_id, "policy_id": policy_id}

    async def run(self, args: Dict[str, Any]) -> Dict[str, Any]:
        name = _check_name(args)
        goal = args.get("goal")
        if not isinstance(goal, str) or not goal.strip():
            raise WorklistError("goal is required")
        fields = {
            **self._fields,
            "session_id": get_session_id(),
            "request_id": get_request_id(),
        }
        return await self._call(
            {"op": "create", "name": name, "goal": goal.strip(), "fields": fields}
        )


class WorklistPutTool(_WorklistTool):
    name = "worklist_put"
    description = (
        "Write entries to a worklist. Each entry sets a key to a value: any JSON you "
        "choose. A null value removes the key. Record what you learn or decide as you "
        "go, an item or a batch at a time; every put is kept when it returns, so a "
        "failed turn loses nothing already written. To pass recorded values to another "
        "tool without retyping them, give that tool's argument "
        '{"$worklist": {"name": ..., "prefix": ..., "limit"?: ..., "offset"?: ...}}: it '
        "becomes the list of current values whose keys start with prefix, sorted by key. "
        "So store each item another tool will take under its own key, with a shared "
        "prefix and zero-padded numbers or ids (save:0001, save:0002), and its value in "
        "exactly the shape that tool's argument takes for one item. Never store many "
        "items in one value: a reference then passes one list holding a list."
    )
    parameters = {
        "type": "object",
        "properties": {
            "name": _NAME_PARAM,
            "entries": {
                "type": "array",
                "description": "The entries to write, in order.",
                "items": {
                    "type": "object",
                    "properties": {
                        "key": {"type": "string"},
                        "value": {"description": "Any JSON value; null removes the key."},
                    },
                    "required": ["key", "value"],
                },
            },
        },
        "required": ["name", "entries"],
    }

    async def run(self, args: Dict[str, Any]) -> Dict[str, Any]:
        name = _check_name(args)
        entries = args.get("entries")
        if (
            not isinstance(entries, list)
            or not entries
            or not all(
                isinstance(entry, dict) and isinstance(entry.get("key"), str) and entry["key"]
                for entry in entries
            )
        ):
            raise WorklistError("entries must be a list of {key, value} with string keys")
        return await self._call(
            {
                "op": "put",
                "name": name,
                "entries": [{"key": e["key"], "value": e.get("value")} for e in entries],
            }
        )


class WorklistGetTool(_WorklistTool):
    name = "worklist_get"
    description = (
        "Read a worklist's current values, sorted by key: the keys asked for, the keys "
        "that start with prefix, or all of them. Each comes with the time it was last "
        f"written. At most limit entries come back ({_GET_LIMIT} by default), from "
        "offset; total says how many matched, and next_offset where the next page "
        "starts. keys_only returns just the keys: use it to see what a large "
        "worklist holds before reading values."
    )
    parameters = {
        "type": "object",
        "properties": {
            "name": _NAME_PARAM,
            "keys": {"type": "array", "items": {"type": "string"}},
            "prefix": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1},
            "offset": {"type": "integer", "minimum": 0},
            "keys_only": {"type": "boolean"},
        },
        "required": ["name"],
    }

    async def run(self, args: Dict[str, Any]) -> Dict[str, Any]:
        name = _check_name(args)
        keys = args.get("keys")
        prefix = args.get("prefix")
        if keys is not None and not (
            isinstance(keys, list) and all(isinstance(key, str) for key in keys)
        ):
            raise WorklistError("keys must be a list of strings")
        if prefix is not None and not isinstance(prefix, str):
            raise WorklistError("prefix must be a string")
        limit = args.get("limit")
        offset = args.get("offset")
        _check_whole_number("limit", limit, minimum=1)
        _check_whole_number("offset", offset, minimum=0)
        return await self._call(
            {
                "op": "get",
                "name": name,
                "keys": keys,
                "prefix": prefix,
                "limit": _GET_LIMIT if limit is None else limit,
                "offset": offset or 0,
                "keys_only": bool(args.get("keys_only")),
            }
        )


class WorklistListTool(_WorklistTool):
    name = "worklist_list"
    description = (
        "List your worklists: each one's name, goal, when it was created and last "
        "written, and how many keys it holds. Check it at the start of a long or "
        "goal-oriented request for a job already started."
    )
    parameters = {"type": "object", "properties": {}}

    async def run(self, args: Dict[str, Any]) -> Dict[str, Any]:
        return await self._call({"op": "list"})


class WorklistRemoveTool(_WorklistTool):
    name = "worklist_remove"
    description = (
        "Delete a worklist when its job is done or dropped. State the outcome in your "
        "reply first: the worklist is gone after this."
    )
    parameters = {
        "type": "object",
        "properties": {"name": _NAME_PARAM},
        "required": ["name"],
    }

    async def run(self, args: Dict[str, Any]) -> Dict[str, Any]:
        return await self._call({"op": "remove", "name": _check_name(args)})


def build_worklist_tools(
    *,
    host_api_url: str,
    token: str,
    agent_id: str,
    app_id: str | None = None,
    policy_id: str | None = None,
    retention_days: int = DEFAULT_RETENTION_DAYS,
) -> list[Any]:
    """The five worklist tools for one agent's request."""
    relay = _Relay(host_api_url, token)
    return [
        WorklistCreateTool(
            relay, retention_days, agent_id=agent_id, app_id=app_id, policy_id=policy_id
        ),
        WorklistPutTool(relay, retention_days),
        WorklistGetTool(relay, retention_days),
        WorklistListTool(relay, retention_days),
        WorklistRemoveTool(relay, retention_days),
    ]


def has_worklist_refs(arguments: Any) -> bool:
    """Whether any top-level argument is a ``$worklist`` reference."""
    return isinstance(arguments, dict) and any(
        _is_ref(value) for value in arguments.values()
    )


def _is_ref(value: Any) -> bool:
    return isinstance(value, dict) and set(value) == {WORKLIST_REF}


async def fill_worklist_refs(
    *, host_api_url: str, token: str, arguments: Dict[str, Any]
) -> Dict[str, Any]:
    """``arguments`` with each ``$worklist`` reference replaced by its values.

    Raises ``WorklistError`` when a reference is malformed, names no worklist,
    or matches no key.
    """
    relay = _Relay(host_api_url, token)
    filled = dict(arguments)
    for argument, value in arguments.items():
        if not _is_ref(value):
            continue
        ref = value[WORKLIST_REF]
        if not isinstance(ref, dict):
            raise WorklistError(f"{argument}: {WORKLIST_REF} must be an object")
        name = _check_name(ref)
        prefix = ref.get("prefix")
        if not isinstance(prefix, str):
            raise WorklistError(f"{argument}: {WORKLIST_REF} needs a string prefix")
        limit, offset = ref.get("limit"), ref.get("offset")
        for label, number in (("limit", limit), ("offset", offset)):
            try:
                _check_whole_number(label, number, minimum=0)
            except WorklistError as exc:
                raise WorklistError(f"{argument}: {exc}") from None
        answer = await _run(
            relay,
            {"op": "values", "name": name, "prefix": prefix, "limit": limit, "offset": offset},
        )
        filled[argument] = answer["values"]
    return filled


__all__ = [
    "DEFAULT_RETENTION_DAYS",
    "WORKLIST_PROMPT",
    "WORKLIST_REF",
    "WORKLIST_TOOL_NAMES",
    "WORKLISTS_FOLDER",
    "WorklistError",
    "build_worklist_tools",
    "fill_worklist_refs",
    "has_worklist_refs",
]
