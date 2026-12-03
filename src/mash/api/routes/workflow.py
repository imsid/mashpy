"""Workflow API routes."""

from __future__ import annotations

from typing import Any, AsyncIterator, Optional

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse

from mash.workflows import (
    DuplicateWorkflowRunError,
    WorkflowDefinitionError,
    WorkflowInputValidationError,
    WorkflowNotFoundError,
    WorkflowIdentityRequiredError,
    WorkflowResumeNotSupportedError,
    WorkflowScheduleError,
)
from mash.policies import PolicyNotFoundError
from mash.workflows.runs import run_session_id

from .common import (
    APIError,
    RunWorkflowRequest,
    build_runtime_event_sse_payload,
    get_workflow_service,
    normalize_optional_text,
    parse_limit,
    require_app_id,
    require_policy_id,
    success,
)


def _run_summary(run: Any) -> dict[str, Any]:
    return {
        "run_id": run.run_id,
        "workflow_id": run.workflow_id,
        "dedup_key": run.dedup_key,
        "status": run.status,
        "exit_reason": run.exit_reason,
        "tick": run.tick,
        "next_tick_at": run.next_tick_at,
        "schedule": run.schedule,
        "origin_session_id": run.origin_session_id,
        "created_at": run.created_at,
        "started_at": run.started_at,
        "finished_at": run.finished_at,
        "error": run.error,
    }


def build_workflow_router() -> APIRouter:
    router = APIRouter()

    @router.get("/workflow")
    async def list_workflows(request: Request) -> dict[str, Any]:
        workflow_service = get_workflow_service(request)
        workflows = await workflow_service.list_workflows()
        return success({"workflows": workflows})

    @router.get("/workflow/{workflow_id}")
    async def get_workflow_definition(
        request: Request,
        workflow_id: str,
    ) -> dict[str, Any]:
        workflow_service = get_workflow_service(request)
        definition = await workflow_service.get_workflow_definition(
            workflow_id.strip()
        )
        return success(definition)

    @router.post("/workflow/{workflow_id}/run")
    async def run_workflow(
        request: Request,
        workflow_id: str,
        body: RunWorkflowRequest,
    ) -> dict[str, Any]:
        workflow_service = get_workflow_service(request)
        app_id = require_app_id(body.app_id) if body.app_id is not None else None
        policy_id = require_policy_id(body.policy_id) if body.policy_id is not None else None
        try:
            run = await workflow_service.start_run(
                workflow_id.strip(),
                dedup_key=normalize_optional_text(body.dedup_key),
                workflow_input=body.input,
                schedule=body.schedule,
                max_attempts=body.max_attempts,
                origin_session_id=normalize_optional_text(body.origin_session_id),
                app_id=app_id,
                policy_id=policy_id,
            )
        except (
            WorkflowNotFoundError,
            WorkflowInputValidationError,
            WorkflowIdentityRequiredError,
            WorkflowScheduleError,
            WorkflowDefinitionError,
            DuplicateWorkflowRunError,
            PolicyNotFoundError,
        ):
            raise
        except ValueError as exc:
            raise APIError(
                code="INVALID_REQUEST", message=str(exc), status_code=400
            ) from exc
        except Exception as exc:
            raise APIError(
                code="WORKFLOW_RUN_FAILED",
                message=str(exc),
                status_code=500,
            ) from exc
        return success(
            {
                "run_id": run.run_id,
                "workflow_id": run.workflow_id,
                "status": run.status,
            }
        )

    async def _list_runs(
        request: Request,
        workflow_id: str | None,
        *,
        status: Optional[str],
        start_time: Optional[str],
        end_time: Optional[str],
        limit: Optional[int],
        offset: Optional[int],
        sort_desc: bool,
        origin_session_id: Optional[str] = None,
    ) -> dict[str, Any]:
        workflow_service = get_workflow_service(request)
        resolved_limit = parse_limit(limit, default=50, max_value=200)
        resolved_offset = max(0, int(offset or 0))
        runs = await workflow_service.list_runs(
            workflow_id,
            status=status,
            start_time=start_time,
            end_time=end_time,
            limit=resolved_limit + 1,
            offset=resolved_offset,
            sort_desc=sort_desc,
            origin_session_id=origin_session_id,
        )
        return {
            "runs": [_run_summary(run) for run in runs[:resolved_limit]],
            "limit": resolved_limit,
            "offset": resolved_offset,
            "has_more": len(runs) > resolved_limit,
        }

    @router.get("/workflow-runs")
    async def list_all_workflow_runs(
        request: Request,
        status: Optional[str] = Query(default=None),
        start_time: Optional[str] = Query(default=None),
        end_time: Optional[str] = Query(default=None),
        limit: Optional[int] = Query(default=50),
        offset: Optional[int] = Query(default=0),
        sort_desc: bool = Query(default=True),
        origin_session_id: Optional[str] = Query(default=None),
    ) -> dict[str, Any]:
        """Every workflow's runs, composed ones included, newest first;
        ``origin_session_id`` keeps the runs that session started."""
        return success(
            await _list_runs(
                request,
                None,
                status=status,
                start_time=start_time,
                end_time=end_time,
                limit=limit,
                offset=offset,
                sort_desc=sort_desc,
                origin_session_id=origin_session_id,
            )
        )

    @router.get("/workflow/{workflow_id}/runs")
    async def list_workflow_runs(
        request: Request,
        workflow_id: str,
        status: Optional[str] = Query(default=None),
        start_time: Optional[str] = Query(default=None),
        end_time: Optional[str] = Query(default=None),
        limit: Optional[int] = Query(default=50),
        offset: Optional[int] = Query(default=0),
        sort_desc: bool = Query(default=True),
    ) -> dict[str, Any]:
        page = await _list_runs(
            request,
            workflow_id.strip(),
            status=status,
            start_time=start_time,
            end_time=end_time,
            limit=limit,
            offset=offset,
            sort_desc=sort_desc,
        )
        return success({"workflow_id": workflow_id.strip(), **page})

    @router.get("/workflow/{workflow_id}/runs/{run_id}")
    async def get_workflow_run(
        request: Request,
        workflow_id: str,
        run_id: str,
    ) -> dict[str, Any]:
        workflow_service = get_workflow_service(request)
        run = await workflow_service.get_run(workflow_id.strip(), run_id.strip())
        return success(
            {
                "run_id": run.run_id,
                "workflow_id": run.workflow_id,
                "dedup_key": run.dedup_key,
                "status": run.status,
                "created_at": run.created_at,
                "started_at": run.started_at,
                "finished_at": run.finished_at,
                "error": run.error,
                "workflow_input": run.workflow_input,
                "origin_session_id": run.origin_session_id,
                # The session the run's agent steps share.
                "agent_session_id": run_session_id(run.run_id),
                "app_id": run.app_id,
                "policy_id": run.policy_id,
                "result": run.result,
                "schedule": run.schedule,
                "tick": run.tick,
                "next_tick_at": run.next_tick_at,
                "exit_reason": run.exit_reason,
                "max_attempts": run.max_attempts,
                "steps": run.steps,
                "definition": run.definition,
            }
        )

    @router.post("/workflow/{workflow_id}/runs/{run_id}/resume")
    async def resume_workflow_run(
        request: Request,
        workflow_id: str,
        run_id: str,
    ) -> dict[str, Any]:
        workflow_service = get_workflow_service(request)
        try:
            run = await workflow_service.resume_run(workflow_id.strip(), run_id.strip())
        except (WorkflowNotFoundError, WorkflowResumeNotSupportedError):
            raise
        except Exception as exc:
            raise APIError(
                code="WORKFLOW_RESUME_FAILED", message=str(exc), status_code=500
            ) from exc
        return success(
            {
                "run_id": run.run_id,
                "workflow_id": run.workflow_id,
                "status": run.status,
            }
        )

    @router.post("/workflow/{workflow_id}/runs/{run_id}/cancel")
    async def cancel_workflow_run(
        request: Request,
        workflow_id: str,
        run_id: str,
    ) -> dict[str, Any]:
        """Cancel a run: at once when it waits, at the next step boundary mid-tick."""
        workflow_service = get_workflow_service(request)
        run = await workflow_service.cancel_run(workflow_id.strip(), run_id.strip())
        return success(
            {
                "run_id": run.run_id,
                "workflow_id": run.workflow_id,
                "status": run.status,
                "exit_reason": run.exit_reason,
            }
        )

    @router.get("/workflow/{workflow_id}/runs/{run_id}/step-events")
    async def list_workflow_run_step_events(
        request: Request,
        workflow_id: str,
        run_id: str,
    ) -> dict[str, Any]:
        workflow_service = get_workflow_service(request)
        events = await workflow_service.list_run_step_events(
            workflow_id.strip(), run_id.strip()
        )
        return success(
            {"workflow_id": workflow_id.strip(), "run_id": run_id.strip(), "events": events}
        )

    @router.get("/workflow/{workflow_id}/runs/{run_id}/events")
    async def stream_workflow_run_events(
        request: Request,
        workflow_id: str,
        run_id: str,
    ) -> StreamingResponse:
        workflow_service = get_workflow_service(request)
        events = await workflow_service.stream_run_events(
            workflow_id.strip(),
            run_id.strip(),
        )

        async def _generate() -> AsyncIterator[str]:
            try:
                async for event in events:
                    if await request.is_disconnected():
                        break
                    if event.comment:
                        yield f": {event.comment}\n\n"
                        continue
                    yield build_runtime_event_sse_payload(event.event, event.data)
            except Exception as exc:
                yield build_runtime_event_sse_payload(
                    "workflow.error",
                    {"workflow_id": workflow_id, "run_id": run_id, "error": str(exc)},
                )

        return StreamingResponse(
            _generate(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )

    return router
