"""H2A relay for calls agent processes make to the host.

The companion starts the request of the agent it routed a message to through
these routes, never directly. The workflow manager starts, schedules, lists,
changes and cancels its conversation's workflow runs and schedules here, and
no other agent may; a run or schedule reports back to the parent request's
session. The routes speak H2A as ``AgentServer`` does (no ``{data}``
envelope), so the companion uses a plain ``AgentClient`` pointed at
``{host}/h2a``. Each call
authenticates with the caller's agent token; the host checks it against the
request's ``parent`` as stored and against its own members, not the caller's
body: a routed request runs only on one of the host's member agents, in the
companion's session, under the parent request's app and policy, and a
workflow runs only when it is one of the host's members. So a caller can
neither reach past the host's members nor name another app or policy.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from mash.agents.companion import COMPANION_AGENT_ID
from mash.agents.workflow_manager import WORKFLOW_MANAGER_AGENT_ID
from mash.runtime.client import (
    AgentClientError,
    AgentUnavailableError,
    SessionPolicyConflictError,
)
from mash.runtime.events import RuntimeEventType
from mash.runtime.host.tokens import agent_for_token
from mash.runtime.requests import parent_request_metadata, validate_request_id
from pydantic import ValidationError

from mash.workflows.definition import WorkflowDefinition
from mash.workflows.schedule import WorkflowScheduleError
from mash.workflows.service import (
    DuplicateWorkflowRunError,
    DuplicateWorkflowScheduleError,
    WorkflowDefinitionError,
    WorkflowInputValidationError,
    WorkflowNotFoundError,
    WorkflowScheduleEndedError,
)

from .common import state_from_request
from .workflow import schedule_edits


def h2a_error(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": code, "message": message}},
        status_code=status_code,
    )


def bearer_token(request: Request) -> str:
    header = request.headers.get("authorization") or ""
    if not header.lower().startswith("bearer "):
        return ""
    return header[7:].strip()


async def _stored_metadata(store, request_id: str) -> dict:
    """The request metadata stored with a request's accepted event, or {}."""
    events = await store.list_request_events(request_id)
    accepted = next(
        (e for e in events if e.event_type == RuntimeEventType.INVOKE_AGENT_START.value),
        None,
    )
    if accepted is None:
        return {}
    return dict((accepted.payload or {}).get("request_metadata") or {})


def build_h2a_router() -> APIRouter:
    router = APIRouter(prefix="/h2a")

    def _caller(request: Request) -> str | JSONResponse:
        state = state_from_request(request)
        if not state.host_secret:
            return h2a_error(503, "H2A_UNAVAILABLE", "host secret is not configured")
        caller = agent_for_token(
            state.host_secret, bearer_token(request), state.host.list_agents()
        )
        if caller is None:
            return h2a_error(401, "UNAUTHORIZED", "Missing or invalid agent token")
        return caller

    @router.post("/agent/{agent_id}/request")
    async def submit_routed_request(request: Request, agent_id: str) -> Response:
        caller = _caller(request)
        if isinstance(caller, JSONResponse):
            return caller
        try:
            body = await request.json()
        except ValueError:
            return h2a_error(400, "INVALID_JSON", "Request body must be valid JSON")
        if not isinstance(body, dict):
            return h2a_error(400, "INVALID_REQUEST", "Request body must be an object")

        parent = body.get("parent")
        try:
            parent_request_metadata(parent, agent_id=agent_id)
        except ValueError as exc:
            return h2a_error(400, "INVALID_PARENT", str(exc))
        if (
            parent.get("kind") != "conversation"
            or caller != COMPANION_AGENT_ID
            or parent.get("agent_id") != caller
        ):
            return h2a_error(
                403, "FORBIDDEN", "only the companion routes a conversation's requests"
            )

        state = state_from_request(request)
        store = state.host.get_runtime_store()
        if store is None:
            return h2a_error(503, "H2A_UNAVAILABLE", "runtime store is not available")
        parent_request_id = str(parent.get("request_id"))
        identity = await store.get_request_identity(parent_request_id)
        if identity is None:
            return h2a_error(400, "INVALID_PARENT", "parent request not found")
        if identity.agent_id != caller:
            return h2a_error(
                403, "FORBIDDEN", f"parent request does not belong to agent '{caller}'"
            )
        if agent_id not in state.host.member_agent_ids():
            return h2a_error(
                403, "FORBIDDEN", f"agent '{agent_id}' is not one of the host's agents"
            )
        stored = await _stored_metadata(store, parent_request_id)
        if (
            parent.get("root_request_id") or parent_request_id,
            parent.get("step", 1),
        ) != (stored.get("root_request_id") or parent_request_id, stored.get("step", 1)):
            return h2a_error(403, "FORBIDDEN", "the routed request must stay in its parent's loop")
        if identity.app_id is None or identity.policy_id is None or identity.policy is None:
            return h2a_error(400, "INVALID_PARENT", "parent request has no app or policy")
        for key in ("app_id", "policy_id", "policy"):
            if key in body and body.get(key) != getattr(identity, key):
                return h2a_error(
                    403, "FORBIDDEN", f"{key} must match the parent request's"
                )

        message = body.get("message")
        session_id = body.get("session_id")
        if not isinstance(message, str) or not message.strip():
            return h2a_error(400, "INVALID_REQUEST", "message is required")
        if not isinstance(session_id, str) or not session_id.strip():
            return h2a_error(400, "INVALID_REQUEST", "session_id is required")
        request_id = body.get("request_id")
        if request_id is not None:
            try:
                validate_request_id(request_id)
            except ValueError as exc:
                return h2a_error(400, "INVALID_REQUEST", str(exc))
        # A routed request runs in the companion's session, where it reads
        # and writes the conversation's board.
        if session_id.strip() != identity.session_id:
            return h2a_error(
                403,
                "FORBIDDEN",
                "a routed request runs in the session of the request that routed it",
            )

        # The event session is the parent's, as stored; the caller's copy is
        # not trusted.
        parent = {k: v for k, v in parent.items() if k != "event_session_id"}
        event_session_id = stored.get("event_session_id")
        if isinstance(event_session_id, str) and event_session_id:
            parent["event_session_id"] = event_session_id

        try:
            client = state.host.get_client(agent_id)
        except ValueError as exc:
            return h2a_error(404, "AGENT_NOT_FOUND", str(exc))
        try:
            submitted_id = await client.post_request(
                message,
                session_id=session_id.strip(),
                structured_output=body.get("structured_output"),
                metadata=body.get("metadata"),
                request_id=request_id,
                context=body.get("context"),
                parent=parent,
                app_id=identity.app_id,
                policy_id=identity.policy_id,
                policy=identity.policy,
            )
        except AgentUnavailableError as exc:
            return h2a_error(503, "AGENT_UNAVAILABLE", str(exc))
        except SessionPolicyConflictError as exc:
            return h2a_error(409, "SESSION_POLICY_MISMATCH", str(exc))
        except AgentClientError as exc:
            return h2a_error(502, "AGENT_ERROR", str(exc))
        return JSONResponse(
            {
                "request_id": submitted_id,
                "agent_id": agent_id,
                "session_id": session_id.strip(),
                "status": "accepted",
            },
            status_code=202,
        )

    async def _own_parent(
        request: Request, parent_request_id: object
    ) -> tuple[str, object, object] | JSONResponse:
        """The caller, the store and the parent's identity, or a refusal.

        Only the workflow manager acts on workflows, and only for its own
        request.
        """
        caller = _caller(request)
        if isinstance(caller, JSONResponse):
            return caller
        if caller != WORKFLOW_MANAGER_AGENT_ID:
            return h2a_error(403, "FORBIDDEN", "only the workflow manager acts on workflows")
        if not isinstance(parent_request_id, str) or not parent_request_id.strip():
            return h2a_error(400, "INVALID_PARENT", "parent request_id is required")
        store = state_from_request(request).host.get_runtime_store()
        if store is None:
            return h2a_error(503, "H2A_UNAVAILABLE", "runtime store is not available")
        identity = await store.get_request_identity(parent_request_id)
        if identity is None:
            return h2a_error(400, "INVALID_PARENT", "parent request not found")
        if identity.agent_id != caller:
            return h2a_error(
                403, "FORBIDDEN", f"parent request does not belong to agent '{caller}'"
            )
        return caller, store, identity

    async def _body(request: Request) -> dict | JSONResponse:
        try:
            body = await request.json()
        except ValueError:
            return h2a_error(400, "INVALID_JSON", "Request body must be valid JSON")
        if not isinstance(body, dict):
            return h2a_error(400, "INVALID_REQUEST", "Request body must be an object")
        return body

    def _run_options(body: dict, parent_request_id: str) -> dict | JSONResponse:
        workflow_input = body.get("input")
        if workflow_input is None:
            workflow_input = {}
        if not isinstance(workflow_input, dict):
            return h2a_error(400, "INVALID_REQUEST", "input must be an object")
        dedup_key = body.get("dedup_key")
        # A key names a position in the parent request, so it cannot reach
        # another request's run.
        if dedup_key is not None and (
            not isinstance(dedup_key, str)
            or not dedup_key.startswith(f"{parent_request_id}-")
        ):
            return h2a_error(
                400, "INVALID_REQUEST", "dedup_key must begin with the parent request id"
            )
        return {
            "workflow_input": workflow_input,
            "dedup_key": dedup_key,
            "max_attempts": body.get("max_attempts", 1),
        }

    async def _start(request: Request, workflow, identity, options: dict) -> Response:
        """Start a run for the parent request's app, policy and session."""
        service = state_from_request(request).host.get_workflow_service()
        try:
            run = await service.start_run(
                workflow,
                **options,
                origin_session_id=identity.session_id,
                app_id=identity.app_id,
                policy_id=identity.policy_id,
                policy=identity.policy,
            )
            status_code = 202
        except DuplicateWorkflowRunError as exc:
            run, status_code = exc.existing_run, 200
        except WorkflowInputValidationError as exc:
            return JSONResponse(
                {
                    "error": {
                        "code": "INVALID_INPUT",
                        "message": str(exc),
                        "details": exc.errors,
                    }
                },
                status_code=422,
            )
        except WorkflowDefinitionError as exc:
            return h2a_error(400, "INVALID_DEFINITION", str(exc))
        except WorkflowNotFoundError as exc:
            return h2a_error(404, "WORKFLOW_NOT_FOUND", str(exc))
        except ValueError as exc:
            return h2a_error(400, "INVALID_REQUEST", str(exc))
        return JSONResponse(_run_payload(run), status_code=status_code)

    @router.post("/workflow/{workflow_id}/run")
    async def run_workflow(request: Request, workflow_id: str) -> Response:
        """Start a member workflow for the parent request; it reports to its session."""
        body = await _body(request)
        if isinstance(body, JSONResponse):
            return body
        parent = body.get("parent")
        parent_request_id = parent.get("request_id") if isinstance(parent, dict) else None
        owned = await _own_parent(request, parent_request_id)
        if isinstance(owned, JSONResponse):
            return owned
        _, _, identity = owned
        if workflow_id not in state_from_request(request).host.member_workflow_ids():
            return h2a_error(
                403, "FORBIDDEN", f"workflow '{workflow_id}' is not one of the host's workflows"
            )
        options = _run_options(body, str(parent_request_id))
        if isinstance(options, JSONResponse):
            return options
        return await _start(request, workflow_id, identity, options)

    @router.post("/workflow-runs")
    async def run_composed_workflow(request: Request) -> Response:
        """Start a workflow the workflow manager composed, from its definition.

        The definition is checked as a registered one is, against the host's
        own agents and code steps.
        """
        body = await _body(request)
        if isinstance(body, JSONResponse):
            return body
        parent = body.get("parent")
        parent_request_id = parent.get("request_id") if isinstance(parent, dict) else None
        owned = await _own_parent(request, parent_request_id)
        if isinstance(owned, JSONResponse):
            return owned
        _, _, identity = owned
        try:
            definition = WorkflowDefinition.model_validate(body.get("definition"))
        except ValidationError as exc:
            return h2a_error(400, "INVALID_DEFINITION", str(exc))
        options = _run_options(body, str(parent_request_id))
        if isinstance(options, JSONResponse):
            return options
        return await _start(request, definition, identity, options)

    async def _schedule(request: Request, workflow, identity, body: dict, options: dict) -> Response:
        """Schedule ``workflow`` for the parent request's app, policy and session."""
        service = state_from_request(request).host.get_workflow_service()
        try:
            schedule = await service.create_schedule(
                workflow,
                cron=body.get("cron"),  # type: ignore[arg-type]
                until=body.get("until"),
                run_now=bool(body.get("run_now")),
                **options,
                origin_session_id=identity.session_id,
                app_id=identity.app_id,
                policy_id=identity.policy_id,
            )
            status_code = 202
        except DuplicateWorkflowScheduleError as exc:
            schedule, status_code = exc.existing_schedule, 200
        except WorkflowInputValidationError as exc:
            return JSONResponse(
                {
                    "error": {
                        "code": "INVALID_INPUT",
                        "message": str(exc),
                        "details": exc.errors,
                    }
                },
                status_code=422,
            )
        except (WorkflowDefinitionError, WorkflowScheduleError) as exc:
            return h2a_error(400, "INVALID_DEFINITION", str(exc))
        except ValueError as exc:
            return h2a_error(400, "INVALID_REQUEST", str(exc))
        return JSONResponse(_schedule_payload(schedule), status_code=status_code)

    @router.post("/workflow/{workflow_id}/schedule")
    async def schedule_workflow(request: Request, workflow_id: str) -> Response:
        """Schedule a member workflow for the parent request; its reports come back
        to the parent request's session."""
        body = await _body(request)
        if isinstance(body, JSONResponse):
            return body
        parent = body.get("parent")
        parent_request_id = parent.get("request_id") if isinstance(parent, dict) else None
        owned = await _own_parent(request, parent_request_id)
        if isinstance(owned, JSONResponse):
            return owned
        _, _, identity = owned
        if workflow_id not in state_from_request(request).host.member_workflow_ids():
            return h2a_error(
                403, "FORBIDDEN", f"workflow '{workflow_id}' is not one of the host's workflows"
            )
        options = _run_options(body, str(parent_request_id))
        if isinstance(options, JSONResponse):
            return options
        return await _schedule(request, workflow_id, identity, body, options)

    @router.post("/workflow-schedules")
    async def schedule_composed_workflow(request: Request) -> Response:
        """Schedule a workflow the workflow manager composed, for the parent request.

        The schedule takes the parent request's app, policy and session; its
        reports come back to that session.
        """
        body = await _body(request)
        if isinstance(body, JSONResponse):
            return body
        parent = body.get("parent")
        parent_request_id = parent.get("request_id") if isinstance(parent, dict) else None
        owned = await _own_parent(request, parent_request_id)
        if isinstance(owned, JSONResponse):
            return owned
        _, _, identity = owned
        try:
            definition = WorkflowDefinition.model_validate(body.get("definition"))
        except ValidationError as exc:
            return h2a_error(400, "INVALID_DEFINITION", str(exc))
        options = _run_options(body, str(parent_request_id))
        if isinstance(options, JSONResponse):
            return options
        return await _schedule(request, definition, identity, body, options)

    def _same_owner(run, identity) -> bool:
        return (
            run.origin_session_id == identity.session_id
            and (run.app_id, run.policy_id) == (identity.app_id, identity.policy_id)
        )

    @router.get("/runs")
    async def list_session_runs(request: Request) -> Response:
        """The runs the parent request's session started, newest first."""
        owned = await _own_parent(request, request.query_params.get("parent_request_id"))
        if isinstance(owned, JSONResponse):
            return owned
        _, _, identity = owned
        if not identity.session_id:
            return JSONResponse({"runs": []})
        service = state_from_request(request).host.get_workflow_service()
        runs = await service.list_session_runs(identity.session_id)
        return JSONResponse(
            {"runs": [_run_payload(run) for run in runs if _same_owner(run, identity)]}
        )

    @router.post("/runs/{run_id:path}/cancel")
    async def cancel_session_run(request: Request, run_id: str) -> Response:
        """Cancel one of the runs the parent request's session started."""
        body = await _body(request)
        if isinstance(body, JSONResponse):
            return body
        parent = body.get("parent")
        parent_request_id = parent.get("request_id") if isinstance(parent, dict) else None
        owned = await _own_parent(request, parent_request_id)
        if isinstance(owned, JSONResponse):
            return owned
        _, _, identity = owned
        service = state_from_request(request).host.get_workflow_service()
        try:
            run = await service.get_run_by_id(run_id)
        except WorkflowNotFoundError:
            return h2a_error(404, "RUN_NOT_FOUND", "Workflow run not found")
        if not _same_owner(run, identity):
            return h2a_error(404, "RUN_NOT_FOUND", "Workflow run not found")
        run = await service.cancel_run(run.workflow_id, run.run_id)
        return JSONResponse(_run_payload(run))

    @router.get("/schedules")
    async def list_session_schedules(request: Request) -> Response:
        """The schedules the parent request's session set up, newest first."""
        owned = await _own_parent(request, request.query_params.get("parent_request_id"))
        if isinstance(owned, JSONResponse):
            return owned
        _, _, identity = owned
        if not identity.session_id:
            return JSONResponse({"schedules": []})
        service = state_from_request(request).host.get_workflow_service()
        schedules = await service.list_schedules(origin_session_id=identity.session_id)
        return JSONResponse(
            {
                "schedules": [
                    _schedule_payload(schedule)
                    for schedule in schedules
                    if _same_owner(schedule, identity)
                ]
            }
        )

    @router.post("/schedules/{schedule_id:path}/{action}")
    async def change_session_schedule(request: Request, schedule_id: str, action: str) -> Response:
        """Edit, pause, resume or cancel one of the parent request's session's schedules.

        An edit's body names the fields it changes (``cron``, ``until``,
        ``input``, ``max_attempts``); a null ``until`` removes the end.
        """
        if action not in ("edit", "pause", "resume", "cancel"):
            return h2a_error(404, "NOT_FOUND", f"unknown schedule action '{action}'")
        body = await _body(request)
        if isinstance(body, JSONResponse):
            return body
        parent = body.get("parent")
        parent_request_id = parent.get("request_id") if isinstance(parent, dict) else None
        owned = await _own_parent(request, parent_request_id)
        if isinstance(owned, JSONResponse):
            return owned
        _, _, identity = owned
        service = state_from_request(request).host.get_workflow_service()
        try:
            schedule = await service.get_schedule(schedule_id, runs=1)
        except WorkflowNotFoundError:
            return h2a_error(404, "SCHEDULE_NOT_FOUND", "Workflow schedule not found")
        if not _same_owner(schedule, identity):
            return h2a_error(404, "SCHEDULE_NOT_FOUND", "Workflow schedule not found")
        try:
            if action == "edit":
                unknown = set(body) - {"parent", "cron", "until", "input", "max_attempts"}
                if unknown:
                    return h2a_error(
                        400, "INVALID_REQUEST", f"unknown edit fields: {sorted(unknown)}"
                    )
                schedule = await service.edit_schedule(
                    schedule.schedule_id,
                    **schedule_edits({k: v for k, v in body.items() if k != "parent"}),
                )
            else:
                change = {
                    "pause": service.pause_schedule,
                    "resume": service.resume_schedule,
                    "cancel": service.cancel_schedule,
                }[action]
                schedule = await change(schedule.schedule_id)
        except WorkflowScheduleEndedError as exc:
            return h2a_error(409, "SCHEDULE_ENDED", str(exc))
        except WorkflowInputValidationError as exc:
            return JSONResponse(
                {"error": {"code": "INVALID_INPUT", "message": str(exc), "details": exc.errors}},
                status_code=422,
            )
        except ValueError as exc:
            return h2a_error(400, "INVALID_REQUEST", str(exc))
        return JSONResponse(_schedule_payload(schedule))

    return router


def _run_payload(run) -> dict:
    return {
        "run_id": run.run_id,
        "workflow_id": run.workflow_id,
        "status": run.status,
        "schedule_id": run.schedule_id,
        "created_at": run.created_at,
        "result": run.result,
        "error": run.error,
    }


def _schedule_payload(schedule) -> dict:
    return {
        "schedule_id": schedule.schedule_id,
        "workflow_id": schedule.workflow_id,
        "cron": schedule.cron,
        "until": schedule.until,
        "status": schedule.status,
        "end_reason": schedule.end_reason,
        "next_fire_at": schedule.next_fire_at,
        "fires": schedule.fires,
        "failures": schedule.failures,
        "last_run_id": schedule.last_run_id,
        "last_output": schedule.last_output,
        "workflow_input": schedule.workflow_input,
        "max_attempts": schedule.max_attempts,
        "created_at": schedule.created_at,
    }


__all__ = ["bearer_token", "build_h2a_router", "h2a_error"]
