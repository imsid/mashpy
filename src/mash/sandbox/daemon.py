"""The sandbox daemon: runs one policy's code inside its sandbox.

``mash sandbox serve`` runs this app in each policy's sandbox as root.
Everything it does in a workspace it does as the calling agent's own uid, in
its folder ``<workspaces>/<agent_id>``, creating both on first use
(``agent_users.py``):

- ``POST /exec`` runs ``bash -c <command>``, with optional stdin. Each call is a
  fresh shell with a clean environment: nothing from the daemon's environment
  reaches it.
- ``GET`` and ``PUT /files/<agent_id>/<path>`` read and write one file's bytes.
- ``/ports/<n>/<path>`` proxies HTTP to a server listening on port ``n`` in the
  sandbox.
- ``/shell`` (websocket) runs an interactive shell as an agent that has used
  the sandbox (``?agent=<id>``) or as root (``?root=1``), for an operator's
  ``mash sandbox shell`` (``shell.py``).

Every route but ``/health`` requires ``Authorization: Bearer <token>``, the
policy's sandbox token (``mash.sandbox.tokens``). The host is the only caller.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import posixpath
import re
import signal
import tempfile
from dataclasses import dataclass
from typing import Any, AsyncIterator, Dict, Mapping, Optional

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket

from .agent_users import AgentUsers
from .shell import run_shell, shell_size, shell_term

MASH_SANDBOX_TOKEN_ENV = "MASH_SANDBOX_TOKEN"
SANDBOX_PORT = 9000
WORKSPACES_ROOT = "/home/agent/workspaces"

BASH_DEFAULT_TIMEOUT = 30
# Longest a command may run: one call holds a sandbox slot that long.
BASH_MAX_TIMEOUT = 1800
# The most output one command returns. It guards the daemon and the event
# log against runaway output; the runtime saves long output as a file for the
# model, so this is not a context limit.
MAX_OUTPUT_BYTES = 10 * 1024 * 1024
# Largest file /files reads or writes.
MAX_FILE_BYTES = 100 * 1024 * 1024

_AGENT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
# Agent ids name folders, so they are kept to a safe charset.
_AGENT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
# Time between asking a timed-out command to stop and killing what is left.
_KILL_GRACE = 2.0
# How long a file read or write may take.
_FILE_TIMEOUT = 120.0
# Extra variables a caller may set for a command: the host passes link URLs.
_EXTRA_ENV_NAME = re.compile(r"^MASH_[A-Z0-9_]{1,64}$")
# Headers that describe one hop, not the message; never forwarded by the proxy.
_HOP_HEADERS = frozenset(
    {
        "authorization",
        "connection",
        "content-encoding",
        "content-length",
        "host",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)

# Runs as the agent's uid. The command runs in the background so that a TERM
# from the daemon kills its whole process group. A background command gets
# /dev/null as stdin unless stdin is redirected explicitly.
_WRAPPER = (
    'mkdir -p -- "$1" && cd -- "$1" || exit 1\n'
    "trap 'kill -KILL 0' TERM\n"
    '/bin/bash -c "$2" <&0 &\n'
    'wait "$!"\n'
)
# Runs as the agent's uid: read or write one file in the agent's folder.
_READ_FILE = 'cd -- "$1" 2>/dev/null && test -f "$2" && exec cat -- "$2"\nexit 44\n'
_WRITE_FILE = (
    'mkdir -p -- "$1" && cd -- "$1" || exit 1\n'
    'mkdir -p -- "$(dirname -- "$2")" && exec cat > "$2"\n'
)
# Exit status of _READ_FILE when the path is not a regular file.
_NOT_A_FILE = 44


def build_bash_env(
    uid: Optional[int],
    working_dir: str,
    extra: Optional[Mapping[str, str]] = None,
) -> Dict[str, str]:
    """The clean environment bash starts with.

    Nothing from the daemon's environment reaches bash except locale and,
    when bash runs as the current user, its HOME and PATH. An agent's HOME
    is its folder, and Python packages installed with ``pip install --user``
    go to ``<folder>/.local``, so both persist with the folder. ``extra``
    adds the caller's ``MASH_*`` variables.
    """
    if uid is not None:
        home = working_dir
        path = _AGENT_PATH
    else:
        home = os.environ.get("HOME", "/")
        path = os.environ.get("PATH", _AGENT_PATH)
    user_base = os.path.join(working_dir, ".local")
    env = {
        "HOME": home,
        "PATH": f"{os.path.join(user_base, 'bin')}:{path}",
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "PWD": working_dir,
        "PYTHONUSERBASE": user_base,
    }
    env.update(extra or {})
    return env


TIMEOUT_ERROR = f"timeout must be a positive number of seconds, at most {BASH_MAX_TIMEOUT}"


def valid_timeout(timeout: Any) -> bool:
    """Whether ``timeout`` is a number of seconds a command may run for."""
    return (
        not isinstance(timeout, bool)
        and isinstance(timeout, (int, float))
        and 0 < timeout <= BASH_MAX_TIMEOUT
    )


def read_output(out: Any) -> str:
    """A command's output from its file: all of it, up to ``MAX_OUTPUT_BYTES``.

    Past the limit the output says so, with the size the command wrote.
    """
    total = out.seek(0, os.SEEK_END)
    out.seek(0)
    text = out.read(MAX_OUTPUT_BYTES).decode("utf-8", errors="replace").rstrip("\n")
    if total <= MAX_OUTPUT_BYTES:
        return text
    return (
        f"{text}\n\n[Output stopped at the {MAX_OUTPUT_BYTES // (1024 * 1024)} MB limit: "
        f"the command wrote {total:,} bytes. Write output this large to a file and "
        "read it from there.]"
    )


@dataclass(frozen=True)
class ExecResult:
    output: str
    exit_code: int | None
    timed_out: bool = False


def _agent_argv(script: str, uid: Optional[int], folder: str, arg: str) -> list[str]:
    # Variables go in the process's environment, never in argv: any uid can
    # read another process's /proc/<pid>/cmdline, but only the same uid (or
    # root) its environ.
    argv = ["/bin/bash", "-c", script, "mash-exec", folder, arg]
    if uid is not None:
        argv = [
            "setpriv",
            f"--reuid={uid}",
            f"--regid={uid}",
            "--clear-groups",
            "--",
            *argv,
        ]
    return argv


async def run_command(
    command: str,
    *,
    folder: str,
    timeout: float = BASH_DEFAULT_TIMEOUT,
    uid: Optional[int] = None,
    stdin: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> ExecResult:
    """Run ``bash -c command`` in ``folder`` as ``uid`` (None: the current user).

    Returns when bash exits. Output goes to a file rather than a pipe, so a
    process the command leaves running in the background does not hold the
    call open. ``stdin`` is fed to the command; without it, stdin is empty.
    """
    bash_env = build_bash_env(uid, folder, env)
    argv = _agent_argv(_WRAPPER, uid, folder, command)
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as given:
        if stdin is not None:
            given.write(stdin.encode("utf-8"))
            given.seek(0)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=given if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=out,
            stderr=asyncio.subprocess.STDOUT,
            env=bash_env,
            start_new_session=True,
        )
        timed_out = False
        try:
            await asyncio.wait_for(proc.wait(), timeout)
        except asyncio.TimeoutError:
            timed_out = True
            await _stop(proc)
        text = read_output(out)
    if timed_out:
        return ExecResult(output=text, exit_code=None, timed_out=True)
    return ExecResult(output=text, exit_code=proc.returncode)


class FileNotFound(Exception):
    """The path names no regular file in the agent's folder."""


def resolve_workspace_path(path: str) -> Optional[str]:
    """``path`` normalized inside an agent's folder, or None when it leaves it."""
    if not isinstance(path, str) or not path.strip() or "\x00" in path:
        return None
    if path.startswith("/"):
        return None
    normalized = posixpath.normpath(path)
    if normalized in (".", "") or normalized == ".." or normalized.startswith("../"):
        return None
    return normalized


async def read_file(path: str, *, folder: str, uid: Optional[int] = None) -> bytes:
    """Read ``path`` in ``folder`` as ``uid``; raise ``FileNotFound`` when absent."""
    bash_env = build_bash_env(uid, folder)
    proc = await asyncio.create_subprocess_exec(
        *_agent_argv(_READ_FILE, uid, folder, path),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=bash_env,
    )
    data, err = await asyncio.wait_for(proc.communicate(), _FILE_TIMEOUT)
    if proc.returncode == _NOT_A_FILE:
        raise FileNotFound(path)
    if proc.returncode != 0:
        raise OSError(err.decode("utf-8", errors="replace").strip() or "read failed")
    return data


async def write_file(
    path: str, data: bytes, *, folder: str, uid: Optional[int] = None
) -> None:
    """Write ``data`` to ``path`` in ``folder`` as ``uid``, creating parent folders."""
    bash_env = build_bash_env(uid, folder)
    proc = await asyncio.create_subprocess_exec(
        *_agent_argv(_WRITE_FILE, uid, folder, path),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
        env=bash_env,
    )
    _, err = await asyncio.wait_for(proc.communicate(data), _FILE_TIMEOUT)
    if proc.returncode != 0:
        raise OSError(err.decode("utf-8", errors="replace").strip() or "write failed")


async def _stop(proc: asyncio.subprocess.Process) -> None:
    try:
        proc.send_signal(signal.SIGTERM)
        await asyncio.wait_for(proc.wait(), _KILL_GRACE)
    except ProcessLookupError:
        return
    except asyncio.TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()
        await proc.wait()


def _json_error(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status_code)


class _BearerAuthMiddleware:
    """Require ``Authorization: Bearer <token>`` on every route but /health."""

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self._expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] not in ("http", "websocket") or scope.get("path") == "/health":
            await self.app(scope, receive, send)
            return
        supplied = dict(scope.get("headers") or []).get(b"authorization", b"")
        if not hmac.compare_digest(supplied, self._expected):
            if scope["type"] == "websocket":
                await receive()  # websocket.connect
                await send({"type": "websocket.close", "code": 4401})
                return
            response = _json_error(401, "UNAUTHORIZED", "Missing or invalid bearer token")
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


class SandboxDaemon:
    """The app of one policy's sandbox: ``/health``, ``/exec``, ``/files``, ``/ports``,
    ``/shell``."""

    def __init__(
        self,
        *,
        token: str,
        workspaces_root: str = WORKSPACES_ROOT,
        agent_users: Optional[AgentUsers] = None,
    ) -> None:
        if not str(token or "").strip():
            raise ValueError("sandbox token is required")
        self.workspaces_root = workspaces_root
        self.agent_users = agent_users or AgentUsers(workspaces_root)
        self.agent_users.prepare()
        self.app = Starlette(
            routes=[
                Route("/health", self.health, methods=["GET"]),
                Route("/exec", self.exec, methods=["POST"]),
                Route("/files/{agent_id}/{path:path}", self.files, methods=["GET", "PUT"]),
                Route(
                    "/ports/{port:int}/{path:path}",
                    self.ports,
                    methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                ),
                WebSocketRoute("/shell", self.shell),
            ]
        )
        self.app.add_middleware(_BearerAuthMiddleware, token=token)

    async def health(self, request: Request) -> Response:
        del request
        return JSONResponse({"status": "ok"})

    async def exec(self, request: Request) -> Response:
        try:
            payload = await request.json()
        except json.JSONDecodeError:
            return _json_error(400, "INVALID_JSON", "Request body must be valid JSON")
        if not isinstance(payload, dict):
            return _json_error(400, "INVALID_REQUEST", "Request body must be an object")
        agent_id = payload.get("agent_id")
        if not _valid_agent_id(agent_id):
            return _agent_id_error()
        command = payload.get("command")
        if not isinstance(command, str) or not command.strip():
            return _json_error(400, "INVALID_REQUEST", "command is required")
        timeout = payload.get("timeout", BASH_DEFAULT_TIMEOUT)
        if not valid_timeout(timeout):
            return _json_error(400, "INVALID_REQUEST", TIMEOUT_ERROR)
        stdin = payload.get("stdin")
        if stdin is not None and not isinstance(stdin, str):
            return _json_error(400, "INVALID_REQUEST", "stdin must be a string")
        env = payload.get("env") or {}
        if not isinstance(env, dict) or not all(
            isinstance(name, str) and _EXTRA_ENV_NAME.match(name) and isinstance(value, str)
            for name, value in env.items()
        ):
            return _json_error(
                400, "INVALID_REQUEST", "env must map MASH_* names to string values"
            )

        agent = self.agent_users.get(agent_id)
        result = await run_command(
            command,
            folder=agent.folder,
            timeout=float(timeout),
            uid=agent.uid,
            stdin=stdin,
            env=env,
        )
        return JSONResponse(
            {
                "output": result.output,
                "exit_code": result.exit_code,
                "timed_out": result.timed_out,
            }
        )


    async def shell(self, websocket: WebSocket) -> None:
        params = websocket.query_params
        agent_id = params.get("agent")
        root = params.get("root") == "1"
        await websocket.accept()
        if root == bool(agent_id):
            await websocket.close(code=4400, reason="name an agent with agent=<id>, or root=1")
            return
        if root:
            uid, folder = None, self.workspaces_root
            os.makedirs(folder, exist_ok=True)
        else:
            if not _valid_agent_id(agent_id):
                await websocket.close(code=4400, reason="agent id is not valid")
                return
            agent = self.agent_users.find(agent_id)
            if agent is None:
                await websocket.close(
                    code=4404, reason=f"agent '{agent_id}' has not used this sandbox yet"
                )
                return
            uid, folder = agent.uid, agent.folder
        cols, rows = shell_size(params.get("cols"), params.get("rows"))
        await run_shell(
            websocket,
            uid=uid,
            folder=folder,
            env=build_bash_env(uid, folder),
            workspaces_root=self.workspaces_root,
            term=shell_term(params.get("term")),
            cols=cols,
            rows=rows,
        )

    async def files(self, request: Request) -> Response:
        agent_id = request.path_params["agent_id"]
        if not _valid_agent_id(agent_id):
            return _agent_id_error()
        path = resolve_workspace_path(request.path_params["path"])
        if path is None:
            return _json_error(
                400, "INVALID_REQUEST", "path must be relative and stay in the agent's folder"
            )
        agent = self.agent_users.get(agent_id)
        if request.method == "PUT":
            data = await request.body()
            if len(data) > MAX_FILE_BYTES:
                return _json_error(
                    413, "FILE_TOO_LARGE", f"files are limited to {MAX_FILE_BYTES} bytes"
                )
            try:
                await write_file(path, data, folder=agent.folder, uid=agent.uid)
            except (OSError, asyncio.TimeoutError) as exc:
                return _json_error(500, "WRITE_FAILED", str(exc) or "write timed out")
            return JSONResponse({"path": path, "bytes": len(data)})
        try:
            data = await read_file(path, folder=agent.folder, uid=agent.uid)
        except FileNotFound:
            return _json_error(404, "FILE_NOT_FOUND", f"no file at '{path}'")
        except (OSError, asyncio.TimeoutError) as exc:
            return _json_error(500, "READ_FAILED", str(exc) or "read timed out")
        if len(data) > MAX_FILE_BYTES:
            return _json_error(
                413, "FILE_TOO_LARGE", f"files are limited to {MAX_FILE_BYTES} bytes"
            )
        return Response(data, media_type="application/octet-stream")

    async def ports(self, request: Request) -> Response:
        port = int(request.path_params["port"])
        if not 1 <= port <= 65535 or port == SANDBOX_PORT:
            return _json_error(400, "INVALID_REQUEST", f"port {port} cannot be proxied")
        url = f"http://127.0.0.1:{port}/{request.path_params['path']}"
        if request.url.query:
            url = f"{url}?{request.url.query}"
        headers = {
            name: value
            for name, value in request.headers.items()
            if name.lower() not in _HOP_HEADERS
        }
        # Both bodies stream through: neither is held whole in memory.
        has_body = "content-length" in request.headers or "transfer-encoding" in request.headers
        client = httpx.AsyncClient(timeout=60.0)
        try:
            upstream = await client.send(
                client.build_request(
                    request.method,
                    url,
                    headers=headers,
                    content=request.stream() if has_body else None,
                ),
                stream=True,
            )
        except httpx.HTTPError as exc:
            await client.aclose()
            return _json_error(
                502, "PORT_UNREACHABLE", f"nothing answered on port {port}: {exc}"
            )

        async def body() -> AsyncIterator[bytes]:
            # Decoded, since Content-Encoding is not passed on. Closed here,
            # not in a background task, so a client that leaves early still
            # releases the connection.
            try:
                async for chunk in upstream.aiter_bytes():
                    yield chunk
            finally:
                await upstream.aclose()
                await client.aclose()

        return StreamingResponse(
            body(),
            status_code=upstream.status_code,
            headers={
                name: value
                for name, value in upstream.headers.items()
                if name.lower() not in _HOP_HEADERS
            },
        )


def _valid_agent_id(agent_id: Any) -> bool:
    return isinstance(agent_id, str) and bool(_AGENT_ID.match(agent_id))


def _agent_id_error() -> JSONResponse:
    return _json_error(
        400,
        "INVALID_REQUEST",
        "agent_id must be 1-128 characters of letters, digits, '.', '_' or '-', "
        "starting with a letter or digit",
    )


def resolve_sandbox_token(explicit_value: str | None = None) -> str | None:
    value = str(explicit_value or os.environ.get(MASH_SANDBOX_TOKEN_ENV) or "").strip()
    return value or None


__all__ = [
    "BASH_DEFAULT_TIMEOUT",
    "BASH_MAX_TIMEOUT",
    "ExecResult",
    "FileNotFound",
    "MASH_SANDBOX_TOKEN_ENV",
    "MAX_FILE_BYTES",
    "SANDBOX_PORT",
    "SandboxDaemon",
    "TIMEOUT_ERROR",
    "WORKSPACES_ROOT",
    "build_bash_env",
    "read_file",
    "resolve_sandbox_token",
    "resolve_workspace_path",
    "read_output",
    "run_command",
    "valid_timeout",
    "write_file",
]
