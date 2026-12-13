"""An interactive shell in a sandbox, over a websocket: the daemon's ``/shell``.

``run_shell`` starts ``bash -i`` on a pty, as the agent's uid in its folder or
as root in the workspaces folder, with the same clean environment ``/exec``
gives commands, so the sandbox token never reaches it. Every shell appends to
one history file at the top of the workspaces.

On the websocket, binary frames carry the terminal's bytes both ways; a text
frame ``{"resize": [cols, rows]}`` resizes the terminal. When bash exits the
socket closes with code 1000 and reason ``exit <status>``; when the socket
closes first, bash's process group is hung up and then killed.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import os
import pty
import re
import signal
import struct
import termios
from typing import Any, Optional

from starlette.websockets import WebSocket, WebSocketDisconnect

HISTORY_FILE = ".admin_history"
DEFAULT_TERM = "xterm-256color"
_TERM = re.compile(r"^[A-Za-z0-9._+-]{1,64}$")
_HANGUP_GRACE = 2.0


def shell_term(value: Optional[str]) -> str:
    return value if value and _TERM.match(value) else DEFAULT_TERM


def shell_size(cols: Any, rows: Any) -> tuple[int, int]:
    def clamp(value: Any, default: int) -> int:
        try:
            return min(max(int(value), 1), 1000)
        except (TypeError, ValueError):
            return default

    return clamp(cols, 80), clamp(rows, 24)


def _set_size(fd: int, cols: int, rows: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def _take_terminal() -> None:
    # In the child, after setsid: make the pty its controlling terminal, so
    # bash has job control and Ctrl-C reaches what it runs.
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def _argv(uid: Optional[int]) -> list[str]:
    argv = ["/bin/bash", "-i"]
    if uid is not None:
        argv = ["setpriv", f"--reuid={uid}", f"--regid={uid}", "--clear-groups", "--", *argv]
    return argv


def _history(workspaces_root: str) -> str:
    path = os.path.join(workspaces_root, HISTORY_FILE)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o666)
    os.close(fd)
    with contextlib.suppress(PermissionError):
        os.chmod(path, 0o666)
    return path


async def run_shell(
    websocket: WebSocket,
    *,
    uid: Optional[int],
    folder: str,
    env: dict[str, str],
    workspaces_root: str,
    term: str,
    cols: int,
    rows: int,
) -> None:
    """Bridge an accepted ``websocket`` to ``bash -i`` until either side ends."""
    master, slave = pty.openpty()
    _set_size(master, cols, rows)
    env = {
        **env,
        "TERM": term,
        "HISTFILE": _history(workspaces_root),
        "PROMPT_COMMAND": "history -a",
    }
    try:
        proc = await asyncio.create_subprocess_exec(
            *_argv(uid),
            stdin=slave,
            stdout=slave,
            stderr=slave,
            cwd=folder,
            env=env,
            start_new_session=True,
            preexec_fn=_take_terminal,
        )
    finally:
        os.close(slave)
    os.set_blocking(master, False)
    loop = asyncio.get_running_loop()
    output: asyncio.Queue[bytes] = asyncio.Queue()

    def readable() -> None:
        try:
            chunk = os.read(master, 65536)
        except BlockingIOError:
            return
        except OSError:
            chunk = b""  # Linux reports EIO once bash and its children are gone.
        if not chunk:
            loop.remove_reader(master)
        output.put_nowait(chunk)

    loop.add_reader(master, readable)

    async def to_client() -> None:
        while chunk := await output.get():
            await websocket.send_bytes(chunk)

    async def from_client() -> None:
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                return
            if message.get("bytes"):
                os.write(master, message["bytes"])
            elif message.get("text"):
                with contextlib.suppress(ValueError, TypeError, KeyError, OSError):
                    cols, rows = json.loads(message["text"])["resize"]
                    _set_size(master, *shell_size(cols, rows))

    sending = asyncio.ensure_future(to_client())
    receiving = asyncio.ensure_future(from_client())
    exited = asyncio.ensure_future(proc.wait())
    tasks = (sending, receiving, exited)
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if _ended_cleanly(sending) and not exited.done():
            # bash closes the terminal just before it exits.
            await asyncio.wait({exited, receiving}, timeout=_HANGUP_GRACE)
        if exited.done() and not receiving.done():
            # bash exited with the client still there: send what is left and
            # report how it exited. A send that failed, or a client that left,
            # ends the shell below instead.
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(sending), 1.0)
            with contextlib.suppress(Exception):
                await websocket.close(code=1000, reason=f"exit {exited.result()}")
    except WebSocketDisconnect:
        pass
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        loop.remove_reader(master)
        await _hang_up(proc)
        os.close(master)


def _ended_cleanly(task: asyncio.Future) -> bool:
    """Whether ``task`` finished on its own, without an error."""
    return task.done() and not task.cancelled() and task.exception() is None


async def _hang_up(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    for sig in (signal.SIGHUP, signal.SIGKILL):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, sig)
        try:
            await asyncio.wait_for(proc.wait(), _HANGUP_GRACE)
            return
        except asyncio.TimeoutError:
            continue


__all__ = ["DEFAULT_TERM", "HISTORY_FILE", "run_shell", "shell_size", "shell_term"]
