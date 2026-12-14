"""Sandbox tools: run code in the request policy's sandbox and move files to it.

``run_code`` runs Python, JavaScript or shell code in the agent's folder of the
sandbox, and ``edit_file`` creates a text file there or replaces one exact piece
of one. ``sandbox_put`` copies a file from the machine the agent process runs
on into that folder, and ``sandbox_get`` copies one back. The tools run in the
agent's runtime and reach the sandbox only through the host's relay
(``{host}/sandbox``), with the agent's token and the current request id; the
host picks the policy from the request.

``sandbox_put`` and ``sandbox_get`` exist only for an agent whose spec declares
file roots (``AgentSpec.sandbox_file_roots()``), and they read and write only
regular files inside those roots. The model chooses the paths, and code in the
sandbox can reach the internet, so a path outside the roots would let it copy
out anything the agent process can read.

An agent whose spec declares sandbox variables (``AgentSpec.sandbox_env()``)
sends them with every ``run_code`` call, so its code, and no other agent's,
sees them, e.g. a read-only database URL.
"""

from __future__ import annotations

import asyncio
import os
import re
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Mapping, Sequence

import httpx

from mash.logging.trace_context import get_request_id
from mash.sandbox.daemon import (
    BASH_MAX_TIMEOUT,
    MAX_FILE_BYTES,
    TIMEOUT_ERROR,
    WORKSPACES_ROOT,
    valid_timeout,
)

from .base import ToolResult

RUN_CODE_DEFAULT_TIMEOUT = 60
# Room on top of the code's own timeout: a first call starts the sandbox.
_RELAY_OVERHEAD_SECONDS = 180.0
_FILE_RELAY_TIMEOUT = 600.0
# language -> (file extension, interpreter, its options)
_LANGUAGES = {
    "python": ("py", "python3", ""),
    "javascript": ("js", "node", ""),
    # A failing command fails the call, rather than hiding behind the last one.
    "shell": ("sh", "bash", "-e -o pipefail "),
}
SANDBOX_TOOL_NAMES = ("run_code", "edit_file", "sandbox_put", "sandbox_get")
# The names the sandbox daemon accepts for a command's extra variables.
SANDBOX_ENV_NAME = re.compile(r"^MASH_[A-Z0-9_]{1,64}$")
# Set by the host on every command; an agent's variables cannot replace them.
RESERVED_SANDBOX_ENV = ("MASH_FILES_URL", "MASH_PORTS_URL")
# Kernel and device pseudo-filesystems, refused even inside a root: they expose
# the process's environment and memory as files.
_PSEUDO_FS = (Path("/proc"), Path("/sys"), Path("/dev"))


class _Relay:
    """The host's sandbox relay, as one agent reaches it."""

    def __init__(self, host_api_url: str, token: str) -> None:
        if not str(host_api_url or "").strip():
            raise ValueError("host API URL is required")
        if not str(token or "").strip():
            raise ValueError("agent token is required")
        self.base_url = f"{host_api_url.rstrip('/')}/sandbox"
        self.headers = {"Authorization": f"Bearer {token}"}


def _request_id() -> str | None:
    return get_request_id() or None


def _error_code(response: httpx.Response) -> str:
    try:
        return str((response.json().get("error") or {}).get("code") or "")
    except ValueError:
        return ""


def _error_message(response: httpx.Response) -> str:
    try:
        error = response.json().get("error") or {}
        return str(error.get("message") or response.text)
    except ValueError:
        return response.text or f"status {response.status_code}"


class FileRoots:
    """The folders on the agent's machine that the sandbox file tools may use."""

    def __init__(self, roots: Sequence[Path | str]) -> None:
        resolved: list[Path] = []
        for root in roots:
            path = Path(root).expanduser()
            if not path.is_absolute():
                raise ValueError(f"sandbox file root {root} must be an absolute path")
            path = path.resolve()
            if _in_pseudo_fs(path):
                raise ValueError(f"sandbox file root {root} is in {path.parts[1]}, which is refused")
            resolved.append(path)
        if not resolved:
            raise ValueError("at least one sandbox file root is required")
        self.paths = tuple(resolved)

    def describe(self) -> str:
        return ", ".join(str(path) for path in self.paths)

    def resolve(self, raw: str) -> Path:
        """The real path of ``raw`` if it lies inside a root; ValueError otherwise.

        A relative path is taken from the first root. Symlinks are followed, so
        a link inside a root that points out of it is refused.
        """
        path = Path(raw)
        if not path.is_absolute():
            path = self.paths[0] / path
        real = path.resolve()
        if _in_pseudo_fs(real) or not any(real.is_relative_to(root) for root in self.paths):
            raise ValueError(f"{raw} is outside the folders you can use: {self.describe()}")
        return real


def _in_pseudo_fs(path: Path) -> bool:
    return any(path.is_relative_to(root) for root in _PSEUDO_FS)


@dataclass(frozen=True)
class SandboxVariable:
    """A variable an agent's code sees in the sandbox, and what it is for the model."""

    value: str
    description: str


def check_sandbox_env(env: Mapping[str, SandboxVariable]) -> dict[str, SandboxVariable]:
    """``env`` when every name is one the sandbox accepts; ValueError otherwise."""
    checked: dict[str, SandboxVariable] = {}
    for name, variable in env.items():
        if not isinstance(name, str) or not SANDBOX_ENV_NAME.match(name):
            raise ValueError(f"sandbox variable {name!r} must match {SANDBOX_ENV_NAME.pattern}")
        if name in RESERVED_SANDBOX_ENV:
            raise ValueError(f"sandbox variable {name!r} is set by the host")
        if not isinstance(variable, SandboxVariable) or not isinstance(variable.value, str):
            raise ValueError(f"sandbox variable {name!r} must be a SandboxVariable with a str value")
        checked[name] = variable
    return checked


class RunCodeTool:
    """Python, JavaScript or shell in the request policy's sandbox."""

    def __init__(
        self,
        *,
        host_api_url: str,
        token: str,
        agent_id: str,
        file_roots: FileRoots | None = None,
        env: Mapping[str, SandboxVariable] | None = None,
    ) -> None:
        self._relay = _Relay(host_api_url, token)
        self._env = {name: variable.value for name, variable in (env or {}).items()}
        folder = f"{WORKSPACES_ROOT}/{agent_id}"
        self.name = "run_code"
        self.description = (
            "Run code on your computer: a Linux sandbox that keeps its files across "
            "your conversations. Use it to analyse data, build files, pages and charts, "
            "keep databases, and run servers.\n"
            "\n"
            "How it runs:\n"
            f"- Each call writes `code` to a file and runs it in your folder, {folder}, "
            "as a new process. Files in the folder persist across calls and "
            "requests; variables and shell state do not, so keep data between "
            "calls in files.\n"
            "- language `python` runs python3, `javascript` runs node, `shell` runs bash, "
            "which stops at the first command that fails.\n"
            "- `code` is passed as it is, so it needs no quoting. Change files with "
            "edit_file.\n"
            "- Output is stdout and stderr together. Long output is saved whole to "
            "a file under tool-results/ in your folder, and you get its path and "
            "size instead: read it with run_code (tail, grep -n, sed -n).\n"
            "- A non-zero exit returns the output and exit code: read the error, fix "
            "the code, run it again.\n"
            "\n"
            "What is installed:\n"
            "- Python 3.12 with pip and uv, and few packages: check with `pip list` and "
            "install what you need first (see below).\n"
            "- Node 22 with npm.\n"
            "- SQLite: the sqlite3 CLI and Python's sqlite3 module. A database is a "
            "file in your folder, e.g. data.db.\n"
            "- git, curl, jq, rg. The sandbox can reach the internet.\n"
            "- Packages: `pip install --user <pkg>` or `npm install <pkg>`, run as "
            "shell. Both install into your folder and persist, so install once and "
            "check with `pip list --user` before installing again.\n"
            "\n"
            "Showing results to the user:\n"
            "- A file at <path> in your folder opens at \"$MASH_FILES_URL/<path>\". "
            "To hand the user an HTML page, chart or CSV, write it to the folder and "
            "print that URL from your code (e.g. `echo \"$MASH_FILES_URL/report.html\"` "
            "or `os.environ['MASH_FILES_URL']`), then give the user the printed link. "
            "Never guess the URL.\n"
            "- A server started in the background on port <n> opens at "
            "\"$MASH_PORTS_URL/<n>/\". Start it detached, e.g. "
            "`nohup python3 -m http.server 8050 >server.log 2>&1 &`, and use relative "
            "URLs in the pages it serves. Servers stop when the sandbox goes idle; "
            "prefer files for pages that need no live server.\n"
            "\n"
            "Handing a file to another tool:\n"
            "- To pass data you built to any tool, write it to a .json file (one "
            "value) or a .jsonl file (one value per line, becoming a list) in the "
            "shape the tool's argument takes, and give that argument "
            '{"$file": "<path>"}. The tool, and the user approving the call, get '
            "the file's contents. Never read the file back to retype it into a call.\n"
            "\n"
            + (
                "Files from elsewhere: copy files in with sandbox_put, from "
                f"{file_roots.describe()} on the agent's machine. "
                if file_roots is not None
                else "Files from elsewhere: write data from tool results into your code. "
            )
            + _describe_env(env or {})
        )
        self.parameters = {
            "type": "object",
            "properties": {
                "language": {
                    "type": "string",
                    "enum": list(_LANGUAGES),
                    "description": "The language of `code`.",
                },
                "code": {"type": "string", "description": "The code to run."},
                "timeout": {
                    "type": "integer",
                    "description": (
                        f"Timeout in seconds (default: {RUN_CODE_DEFAULT_TIMEOUT}, "
                        f"at most {BASH_MAX_TIMEOUT})"
                    ),
                    "default": RUN_CODE_DEFAULT_TIMEOUT,
                    "maximum": BASH_MAX_TIMEOUT,
                },
            },
            "required": ["language", "code"],
        }
        self.requires_approval = False
        self.parallel_safe = False

    async def execute(self, args: Dict[str, Any]) -> ToolResult:
        language = args.get("language")
        if language not in _LANGUAGES:
            return ToolResult.error(f"language must be one of: {', '.join(_LANGUAGES)}")
        code = args.get("code")
        if not isinstance(code, str) or not code.strip():
            return ToolResult.error("No code provided")
        timeout = args.get("timeout", RUN_CODE_DEFAULT_TIMEOUT)
        if not valid_timeout(timeout):
            return ToolResult.error(TIMEOUT_ERROR)
        request_id = _request_id()
        if not request_id:
            return ToolResult.error("run_code runs only within a request")

        extension, interpreter, options = _LANGUAGES[language]
        # The code arrives on stdin and is written to a file as the agent's uid,
        # so it needs no quoting and errors name a real file and line. The code
        # itself gets /dev/null as stdin, as a command would.
        script = f".mash/runs/{uuid.uuid4().hex}.{extension}"
        command = (
            f'mkdir -p .mash/runs && cat > {script} && '
            f'{{ {interpreter} {options}{script} </dev/null; rc=$?; rm -f {script}; exit $rc; }}'
        )
        try:
            async with httpx.AsyncClient(
                timeout=float(timeout) + _RELAY_OVERHEAD_SECONDS
            ) as client:
                response = await client.post(
                    f"{self._relay.base_url}/exec",
                    json={
                        "request_id": request_id,
                        "command": command,
                        "stdin": code,
                        "timeout": timeout,
                        **({"env": self._env} if self._env else {}),
                    },
                    headers=self._relay.headers,
                )
        except httpx.HTTPError as exc:
            return ToolResult.error(f"Error reaching the sandbox: {exc}")

        if response.status_code != 200:
            return ToolResult.error(f"Sandbox error: {_error_message(response)}")
        result = response.json()
        if result.get("timed_out"):
            return ToolResult.error(f"Code timed out after {timeout} seconds")
        output = str(result.get("output") or "")
        exit_code = result.get("exit_code")
        if exit_code == 127 and f"{interpreter}: command not found" in output:
            return ToolResult.error(f"{language} is not installed in this sandbox image")
        if exit_code != 0:
            return ToolResult(
                content=output,
                is_error=False,  # The model reads the error and fixes the code.
                metadata={"exit_code": exit_code},
            )
        return ToolResult.success(output, exit_code=exit_code)

    def preview(self, args: Dict[str, Any]) -> str:
        """``$ <first line>`` for shell, else ``<language>: <first line>``."""
        lines = [line for line in str(args.get("code") or "").splitlines() if line.strip()]
        first = lines[0].strip() if lines else ""
        if len(lines) > 1:
            first += " ..."
        if len(first) > 80:
            first = first[:77] + "..."
        language = str(args.get("language") or "")
        return f"$ {first}" if language == "shell" else f"{language}: {first}"

    def to_llm_format(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.parameters,
        }


def _describe_env(env: Mapping[str, SandboxVariable]) -> str:
    if not env:
        return "The sandbox holds no secrets or credentials."
    lines = "".join(
        f"- {name}: {variable.description}\n" for name, variable in env.items()
    )
    return (
        "\n\nYour code also sees these variables. Read them from the environment; "
        "never print them or write their values into files, which links can serve:\n"
        + lines
    )


class EditFileTool:
    """Create a text file in the sandbox folder, or replace one exact piece of one."""

    def __init__(self, *, host_api_url: str, token: str) -> None:
        self._relay = _Relay(host_api_url, token)
        self.name = "edit_file"
        self.description = (
            "Change a text file in your sandbox folder. `old_text` must appear in the "
            "file exactly once, and is replaced with `new_text`; copy it from the file, "
            "with enough around it to be unique. With `old_text` empty, a new file is "
            "created with `new_text`. Read files with run_code."
        )
        self.parameters = {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path in your sandbox folder, relative to it.",
                },
                "old_text": {
                    "type": "string",
                    "description": "The exact text to replace, or empty to create the file.",
                },
                "new_text": {"type": "string", "description": "The text to put in its place."},
            },
            "required": ["path", "old_text", "new_text"],
        }
        self.requires_approval = False
        self.parallel_safe = False

    async def execute(self, args: Dict[str, Any]) -> ToolResult:
        path = str(args.get("path") or "").strip()
        old_text = args.get("old_text") or ""
        new_text = args.get("new_text")
        if not path:
            return ToolResult.error("path is required")
        if not isinstance(old_text, str) or not isinstance(new_text, str):
            return ToolResult.error("old_text and new_text must be text")
        if old_text == new_text:
            return ToolResult.error("old_text and new_text are the same")
        request_id = _request_id()
        if not request_id:
            return ToolResult.error("edit_file runs only within a request")
        params = {"request_id": request_id, "path": path}
        try:
            async with httpx.AsyncClient(timeout=_FILE_RELAY_TIMEOUT) as client:
                response = await client.get(
                    f"{self._relay.base_url}/files", params=params, headers=self._relay.headers
                )
                exists = response.status_code == 200
                if not exists and _error_code(response) != "FILE_NOT_FOUND":
                    return ToolResult.error(f"Sandbox error: {_error_message(response)}")
                if not old_text:
                    if exists:
                        return ToolResult.error(
                            f"{path} already exists; give old_text to change part of it"
                        )
                    updated = new_text
                else:
                    if not exists:
                        return ToolResult.error(
                            f"no file at {path}; leave old_text empty to create it"
                        )
                    try:
                        text = response.content.decode("utf-8")
                    except UnicodeDecodeError:
                        return ToolResult.error(f"{path} is not a UTF-8 text file")
                    count = text.count(old_text)
                    if count == 0:
                        return ToolResult.error(
                            f"old_text is not in {path}; read the file and copy it exactly"
                        )
                    if count > 1:
                        return ToolResult.error(
                            f"old_text appears {count} times in {path}; include more "
                            "of the text around it so it appears once"
                        )
                    updated = text.replace(old_text, new_text)
                response = await client.put(
                    f"{self._relay.base_url}/files",
                    params=params,
                    content=updated.encode("utf-8"),
                    headers=self._relay.headers,
                )
        except httpx.HTTPError as exc:
            return ToolResult.error(f"Error reaching the sandbox: {exc}")
        if response.status_code != 200:
            return ToolResult.error(f"Sandbox error: {_error_message(response)}")
        return ToolResult.success(f"{'Changed' if old_text else 'Created'} {path}.")

    def to_llm_format(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.parameters,
        }


class SandboxPutTool:
    """Copy a file from the agent's machine into the sandbox folder."""

    def __init__(self, *, host_api_url: str, token: str, file_roots: FileRoots) -> None:
        self._relay = _Relay(host_api_url, token)
        self._roots = file_roots
        self.name = "sandbox_put"
        self.description = (
            "Copy a file from the machine you run on into your sandbox folder, so "
            "run_code can use it. You can copy files from these folders only: "
            f"{file_roots.describe()}. Use it for files your other tools wrote "
            "there. For small data from a tool result, write it into your code "
            "instead.\n"
            f"Files are limited to {MAX_FILE_BYTES // (1024 * 1024)} MB."
        )
        self.parameters = {
            "type": "object",
            "properties": {
                "src": {
                    "type": "string",
                    "description": "Path of the file on your machine, absolute or "
                    f"relative to {file_roots.paths[0]}.",
                },
                "dest": {
                    "type": "string",
                    "description": "Path in your sandbox folder, relative to it, "
                    "e.g. data/sales.csv. Parent folders are created.",
                },
            },
            "required": ["src", "dest"],
        }
        self.requires_approval = False
        self.parallel_safe = False

    async def execute(self, args: Dict[str, Any]) -> ToolResult:
        src = str(args.get("src") or "").strip()
        dest = str(args.get("dest") or "").strip()
        if not src or not dest:
            return ToolResult.error("src and dest are required")
        request_id = _request_id()
        if not request_id:
            return ToolResult.error("sandbox_put runs only within a request")
        try:
            path = self._roots.resolve(src)
            data = await asyncio.to_thread(_read_local, path)
        except ValueError as exc:
            return ToolResult.error(str(exc))
        except OSError as exc:
            return ToolResult.error(f"Cannot read {src}: {exc.strerror or exc}")
        try:
            async with httpx.AsyncClient(timeout=_FILE_RELAY_TIMEOUT) as client:
                response = await client.put(
                    f"{self._relay.base_url}/files",
                    params={"request_id": request_id, "path": dest},
                    content=data,
                    headers=self._relay.headers,
                )
        except httpx.HTTPError as exc:
            return ToolResult.error(f"Error reaching the sandbox: {exc}")
        if response.status_code != 200:
            return ToolResult.error(f"Sandbox error: {_error_message(response)}")
        written = response.json()
        return ToolResult.success(
            f"Copied {written.get('bytes', len(data))} bytes to {written.get('path', dest)} "
            "in your sandbox folder."
        )

    def to_llm_format(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.parameters,
        }


class SandboxGetTool:
    """Copy a file from the sandbox folder to the agent's machine."""

    def __init__(self, *, host_api_url: str, token: str, file_roots: FileRoots) -> None:
        self._relay = _Relay(host_api_url, token)
        self._roots = file_roots
        self.name = "sandbox_get"
        self.description = (
            "Copy a file from your sandbox folder to the machine you run on, for "
            "example a result your other tools need to read. You can write into "
            f"these folders only: {file_roots.describe()}. To show a file to the "
            "user, give them its link from run_code instead.\n"
            f"Files are limited to {MAX_FILE_BYTES // (1024 * 1024)} MB."
        )
        self.parameters = {
            "type": "object",
            "properties": {
                "src": {
                    "type": "string",
                    "description": "Path in your sandbox folder, relative to it.",
                },
                "dest": {
                    "type": "string",
                    "description": "Path on your machine to write, absolute or "
                    f"relative to {file_roots.paths[0]}. Parent folders are "
                    "created. An existing file is replaced.",
                },
            },
            "required": ["src", "dest"],
        }
        self.requires_approval = False
        self.parallel_safe = False

    async def execute(self, args: Dict[str, Any]) -> ToolResult:
        src = str(args.get("src") or "").strip()
        dest = str(args.get("dest") or "").strip()
        if not src or not dest:
            return ToolResult.error("src and dest are required")
        request_id = _request_id()
        if not request_id:
            return ToolResult.error("sandbox_get runs only within a request")
        try:
            path = self._roots.resolve(dest)
        except ValueError as exc:
            return ToolResult.error(str(exc))
        try:
            async with httpx.AsyncClient(timeout=_FILE_RELAY_TIMEOUT) as client:
                response = await client.get(
                    f"{self._relay.base_url}/files",
                    params={"request_id": request_id, "path": src},
                    headers=self._relay.headers,
                )
        except httpx.HTTPError as exc:
            return ToolResult.error(f"Error reaching the sandbox: {exc}")
        if response.status_code != 200:
            return ToolResult.error(f"Sandbox error: {_error_message(response)}")
        try:
            await asyncio.to_thread(_write_local, self._roots, path, response.content)
        except ValueError as exc:
            return ToolResult.error(str(exc))
        except OSError as exc:
            return ToolResult.error(f"Cannot write {path}: {exc.strerror or exc}")
        return ToolResult.success(f"Copied {len(response.content)} bytes to {path}.")

    def to_llm_format(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.parameters,
        }


def _read_local(path: Path) -> bytes:
    # O_NOFOLLOW refuses a symlink swapped in after the path was resolved, and
    # fstat checks the file that was actually opened.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"{path} is not a regular file")
        if info.st_size > MAX_FILE_BYTES:
            raise ValueError(f"{path} is {info.st_size} bytes; the limit is {MAX_FILE_BYTES}")
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as fh:
        return fh.read()


def _write_local(roots: FileRoots, path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # The folders just made must not lead out of the roots through a symlink.
    roots.resolve(str(path))
    # O_NONBLOCK keeps a FIFO planted at the path from blocking the open.
    fd = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644
    )
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"{path} is not a regular file")
        os.set_blocking(fd, True)
        os.ftruncate(fd, 0)
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)


async def write_sandbox_file(
    *, host_api_url: str, token: str, request_id: str, path: str, data: bytes
) -> None:
    """Write ``data`` to ``path`` in the agent's folder of the request's sandbox.

    Raises ``RuntimeError`` when the sandbox refuses the write or cannot be reached.
    """
    relay = _Relay(host_api_url, token)
    try:
        async with httpx.AsyncClient(timeout=_FILE_RELAY_TIMEOUT) as client:
            response = await client.put(
                f"{relay.base_url}/files",
                params={"request_id": request_id, "path": path},
                content=data,
                headers=relay.headers,
            )
    except httpx.HTTPError as exc:
        raise RuntimeError(f"Error reaching the sandbox: {exc}") from exc
    if response.status_code != 200:
        raise RuntimeError(f"Sandbox error: {_error_message(response)}")


async def read_sandbox_file(
    *, host_api_url: str, token: str, request_id: str, path: str, max_bytes: int
) -> bytes:
    """The bytes of ``path`` in the agent's folder of the request's sandbox.

    Raises ``RuntimeError`` when the file is missing or larger than
    ``max_bytes``, or the sandbox refuses the read or cannot be reached.
    """
    relay = _Relay(host_api_url, token)
    try:
        async with httpx.AsyncClient(timeout=_FILE_RELAY_TIMEOUT) as client:
            response = await client.get(
                f"{relay.base_url}/files",
                params={"request_id": request_id, "path": path},
                headers=relay.headers,
            )
    except httpx.HTTPError as exc:
        raise RuntimeError(f"Error reaching the sandbox: {exc}") from exc
    if response.status_code != 200:
        if _error_code(response) == "FILE_NOT_FOUND":
            raise RuntimeError("no such file")
        raise RuntimeError(f"Sandbox error: {_error_message(response)}")
    if len(response.content) > max_bytes:
        raise RuntimeError(
            f"the file is {len(response.content):,} bytes; at most {max_bytes:,} can be read"
        )
    return response.content


def build_sandbox_tools(
    *,
    host_api_url: str,
    token: str,
    agent_id: str,
    file_roots: Sequence[Path | str] = (),
    env: Mapping[str, SandboxVariable] | None = None,
) -> list[Any]:
    """The sandbox tools for one agent.

    ``run_code`` and ``edit_file`` always; ``sandbox_put`` and ``sandbox_get``
    only with ``file_roots``. ``env``
    names the variables ``run_code`` passes to the agent's code.
    """
    roots = FileRoots(file_roots) if file_roots else None
    tools: list[Any] = [
        RunCodeTool(
            host_api_url=host_api_url,
            token=token,
            agent_id=agent_id,
            file_roots=roots,
            env=check_sandbox_env(env or {}),
        ),
        EditFileTool(host_api_url=host_api_url, token=token),
    ]
    if roots is not None:
        tools.append(SandboxPutTool(host_api_url=host_api_url, token=token, file_roots=roots))
        tools.append(SandboxGetTool(host_api_url=host_api_url, token=token, file_roots=roots))
    return tools


__all__ = [
    "RESERVED_SANDBOX_ENV",
    "RUN_CODE_DEFAULT_TIMEOUT",
    "SANDBOX_ENV_NAME",
    "SANDBOX_TOOL_NAMES",
    "EditFileTool",
    "FileRoots",
    "RunCodeTool",
    "SandboxGetTool",
    "SandboxPutTool",
    "SandboxVariable",
    "build_sandbox_tools",
    "check_sandbox_env",
    "write_sandbox_file",
]
