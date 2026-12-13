"""Operators' view of the host's sandboxes, for ``mash sandbox``.

They go through the host's ``SandboxManager``, so they work with any
``SandboxProvider``: Docker's or an app's own.

- ``GET /api/v1/sandboxes`` lists this deployment's sandboxes, running or
  stopped, with the calls in flight in each and the seconds since its last use.
- ``POST /api/v1/sandboxes/{policy_id}/stop`` stops a policy's sandbox, keeping
  its files; refused with ``409 SANDBOX_BUSY`` while a call is in flight.
- ``/api/v1/sandboxes/{policy_id}/shell`` (websocket), only on a host with
  ``MASH_SANDBOX_SHELL=1``: a shell in the policy's sandbox, as an agent
  (``?agent=<id>``) or as root (``?root=1``), relayed to the daemon's
  ``/shell``. It starts a stopped sandbox, and the sandbox counts as in use
  while the shell is open. Closes with the daemon's code and reason, or
  ``4401`` (no API key), ``4404`` (no such policy), ``4403`` (the policy has no
  sandbox) or ``1011`` (the sandbox could not be reached).
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any
from urllib.parse import urlencode

import websockets
from fastapi import APIRouter, Request, WebSocket

from mash.policies import validate_policy_id
from mash.sandbox.manager import SandboxCapacityError, SandboxManager
from mash.sandbox.provider import SandboxUnavailableError

from .common import (
    APIError,
    api_key_from_request,
    api_key_matches,
    state_from_request,
    success,
)

# What the shell route passes on to the daemon's /shell.
_SHELL_PARAMS = ("agent", "root", "term", "cols", "rows")


def _policy_id(value: str) -> str:
    try:
        return validate_policy_id(value)
    except ValueError as exc:
        raise APIError(code="INVALID_REQUEST", message=str(exc), status_code=400) from exc


def _sandboxes(request: Request) -> SandboxManager:
    sandboxes = state_from_request(request).host.get_sandboxes()
    if sandboxes is None:
        raise APIError(
            code="SANDBOX_UNAVAILABLE", message="this host has no sandboxes", status_code=503
        )
    return sandboxes


def build_sandboxes_router() -> APIRouter:
    """``GET /sandboxes`` and ``POST /sandboxes/{policy_id}/stop``, under ``/api/v1``."""
    router = APIRouter(prefix="/sandboxes")

    @router.get("")
    async def list_sandboxes(request: Request) -> dict[str, Any]:
        sandboxes = _sandboxes(request)
        try:
            found = await sandboxes.provider.list()
        except Exception as exc:
            raise APIError(
                code="SANDBOX_UNAVAILABLE", message=str(exc), status_code=503
            ) from exc
        rows = []
        for info in sorted(found, key=lambda info: info.policy_id):
            in_flight, idle = sandboxes.activity(info.policy_id)
            rows.append(
                {
                    "policy_id": info.policy_id,
                    "name": info.name,
                    "running": info.running,
                    "status": info.status,
                    "started_at": info.started_at,
                    "in_flight": in_flight,
                    "idle_seconds": idle,
                }
            )
        return success(rows)

    @router.post("/{policy_id}/stop")
    async def stop_sandbox(request: Request, policy_id: str) -> dict[str, Any]:
        resolved = _policy_id(policy_id)
        try:
            stopped = await _sandboxes(request).stop_if_idle(resolved)
        except Exception as exc:
            raise APIError(
                code="SANDBOX_UNAVAILABLE", message=str(exc), status_code=503
            ) from exc
        if not stopped:
            raise APIError(
                code="SANDBOX_BUSY",
                message=f"the sandbox of '{resolved}' has a call in flight; try again shortly",
                status_code=409,
            )
        return success({"policy_id": resolved, "stopped": True})

    return router


def build_sandbox_shell_router(api_prefix: str) -> APIRouter:
    """The shell websocket. It checks the API key itself: ``/api/v1``'s check
    is a dependency on HTTP requests."""
    router = APIRouter(prefix=f"{api_prefix}/sandboxes")

    @router.websocket("/{policy_id}/shell")
    async def shell(websocket: WebSocket, policy_id: str) -> None:
        state = state_from_request(websocket)
        if state.api_key is not None and not api_key_matches(
            api_key_from_request(websocket), state.api_key
        ):
            await websocket.close(code=4401)
            return
        await websocket.accept()
        sandboxes = state.host.get_sandboxes()
        store = state.host.get_policy_store()
        if sandboxes is None or store is None:
            await websocket.close(code=1011, reason="this host has no sandboxes")
            return
        try:
            resolved = validate_policy_id(policy_id)
        except ValueError as exc:
            await websocket.close(code=4400, reason=str(exc))
            return
        record = await store.get(resolved)
        if record is None:
            await websocket.close(code=4404, reason=f"policy '{resolved}' not found")
            return
        if not record.policy.sandbox:
            await websocket.close(code=4403, reason=f"policy '{resolved}' has no sandbox")
            return
        query = urlencode(
            {name: websocket.query_params[name] for name in _SHELL_PARAMS if name in websocket.query_params}
        )
        try:
            async with sandboxes.hold(resolved) as endpoint:
                await _relay(websocket, endpoint, query)
        except (SandboxUnavailableError, SandboxCapacityError) as exc:
            with contextlib.suppress(Exception):
                await websocket.close(code=1011, reason=str(exc)[:120])

    return router


async def _relay(websocket: WebSocket, endpoint: Any, query: str) -> None:
    base = endpoint.base_url
    if base.startswith("https://"):
        url = "wss://" + base[len("https://"):]
    else:
        url = "ws://" + base[len("http://"):]
    try:
        upstream = await websockets.connect(
            f"{url}/shell?{query}",
            additional_headers={
                **endpoint.headers,
                "Authorization": f"Bearer {endpoint.token}",
            },
            max_size=None,
        )
    except Exception as exc:
        await websocket.close(code=1011, reason=f"the sandbox refused the shell: {exc}"[:120])
        return

    async def to_sandbox() -> None:
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                return
            if message.get("bytes") is not None:
                await upstream.send(message["bytes"])
            elif message.get("text") is not None:
                await upstream.send(message["text"])

    async def from_sandbox() -> None:
        async for message in upstream:
            if isinstance(message, bytes):
                await websocket.send_bytes(message)
            else:
                await websocket.send_text(message)

    tasks = [asyncio.ensure_future(to_sandbox()), asyncio.ensure_future(from_sandbox())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await upstream.close()
        # Pass on how the shell ended: the daemon's code and reason.
        code = upstream.close_code if upstream.close_code not in (None, 1005, 1006) else 1000
        with contextlib.suppress(Exception):
            await websocket.close(code=code, reason=upstream.close_reason or "")


__all__ = ["build_sandbox_shell_router", "build_sandboxes_router"]
