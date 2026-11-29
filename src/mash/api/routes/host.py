"""Host introspection routes: its members, tools, skills and spec snapshot."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from .common import state_from_request, success


def build_host_router() -> APIRouter:
    router = APIRouter()

    @router.get("/host")
    async def get_host(request: Request) -> dict[str, Any]:
        """The host's id, its member agents with their metadata, and its workflows."""
        return success(state_from_request(request).host.describe())

    @router.get("/host/snapshot")
    async def get_host_snapshot(request: Request) -> dict[str, Any]:
        """The host's members and per-agent spec state.

        This is exactly what an eval experiment records at run start, so the
        admin UI can show what is about to be evaluated before running.
        """
        host = state_from_request(request).host
        return success(
            {
                "host_composition": host.members(),
                "agent_spec_snapshot": host.snapshot_agent_specs(),
            }
        )

    @router.get("/tools")
    async def list_tools(request: Request) -> dict[str, Any]:
        state = state_from_request(request)
        return success({"tools": await state.host.describe_tools()})

    @router.get("/skills")
    async def list_skills(request: Request) -> dict[str, Any]:
        state = state_from_request(request)
        return success({"skills": await state.host.describe_skills()})

    return router
