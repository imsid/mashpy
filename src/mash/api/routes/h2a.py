"""H2A relay for calls the companion's process makes to the host.

The companion starts the request of the agent it routed a message to through
these routes, never directly, and starts and reads the workflow runs it routes
to. They speak H2A as ``AgentServer`` does (no ``{data}`` envelope), so the
companion uses a plain ``AgentClient`` pointed at ``{host}/h2a``. Each call
authenticates with the caller's agent token; the host checks it against the
request's ``parent`` and the host snapshot stored with the parent request, not
the caller's body: a routed request runs only on one of the host's agents, in
the companion's session, under the parent request's app and policy, and a
workflow runs only when the host lists it. So a caller can neither widen its
host nor name another app or policy.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from mash.agents.companion import COMPANION_AGENT_ID
from mash.runtime.client import (
    AgentClientError,
    AgentUnavailableError,
    SessionPolicyConflictError,
)
from mash.runtime.events import RuntimeEventType
from mash.runtime.host.host import AgentDisabledError
from mash.runtime.host.tokens import agent_for_token
from mash.runtime.requests import parent_request_metadata, validate_request_id
from mash.workflows.service import (
    DuplicateWorkflowRunError,
    WorkflowInputValidationError,
    WorkflowNotFoundError,
)

from .common import state_from_request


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


async def _stored_host(store, request_id: str) -> dict | None:
    """The host snapshot stored with a request's accepted event, or None."""
    host = (await _stored_metadata(store, request_id)).get("host")
    return dict(host) if isinstance(host, dict) else None


def build_h2a_router() -> APIRouter:
    router = APIRouter(prefix="/h2a")

    def _caller(request: Request) -> str | JSONResponse:
        state = state_from_request(request)
        if not state.host_secret:
            return h2a_error(503, "H2A_UNAVAILABLE", "host secret is not configured")
        caller = agent_for_token(
            state.host_secret, bearer_token(request), state.pool.list_agents()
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
        store = state.pool.get_runtime_store()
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
        # The composition the parent was submitted with, as stored; the body's
        # "host" is the caller's copy and is not trusted.
        stored = await _stored_metadata(store, parent_request_id)
        host = stored.get("host") if isinstance(stored.get("host"), dict) else None
        agents = host.get("agents") if host is not None else None
        if not isinstance(agents, list) or agent_id not in agents:
            return h2a_error(
                403, "FORBIDDEN", f"agent '{agent_id}' is not in the request's host"
            )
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
            client = state.pool.get_client(agent_id)
        except AgentDisabledError as exc:
            return h2a_error(409, "AGENT_DISABLED", str(exc))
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
                host=host,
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
        """The caller, the store and the parent's identity, or a refusal."""
        caller = _caller(request)
        if isinstance(caller, JSONResponse):
            return caller
        if not isinstance(parent_request_id, str) or not parent_request_id.strip():
            return h2a_error(400, "INVALID_PARENT", "parent request_id is required")
        store = state_from_request(request).pool.get_runtime_store()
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

    @router.post("/workflow/{workflow_id}/run")
    async def run_workflow(request: Request, workflow_id: str) -> Response:
        try:
            body = await request.json()
        except ValueError:
            return h2a_error(400, "INVALID_JSON", "Request body must be valid JSON")
        if not isinstance(body, dict):
            return h2a_error(400, "INVALID_REQUEST", "Request body must be an object")
        parent = body.get("parent")
        parent_request_id = parent.get("request_id") if isinstance(parent, dict) else None
        owned = await _own_parent(request, parent_request_id)
        if isinstance(owned, JSONResponse):
            return owned
        _, store, identity = owned
        # The workflows the parent was submitted with, as stored.
        host = await _stored_host(store, parent_request_id)
        workflows = host.get("workflows") if host is not None else None
        if not isinstance(workflows, list) or workflow_id not in workflows:
            return h2a_error(
                403, "FORBIDDEN", f"workflow '{workflow_id}' is not in the request's host"
            )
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
        service = state_from_request(request).pool.get_workflow_service()
        try:
            run = await service.run_workflow(
                workflow_id,
                dedup_key=dedup_key,
                workflow_input=workflow_input,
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
        except WorkflowNotFoundError as exc:
            return h2a_error(404, "WORKFLOW_NOT_FOUND", str(exc))
        except ValueError as exc:
            return h2a_error(400, "INVALID_REQUEST", str(exc))
        return JSONResponse(_run_payload(run), status_code=status_code)

    @router.get("/workflow/{workflow_id}/runs/{run_id}")
    async def get_workflow_run(request: Request, workflow_id: str, run_id: str) -> Response:
        owned = await _own_parent(request, request.query_params.get("parent_request_id"))
        if isinstance(owned, JSONResponse):
            return owned
        _, _, identity = owned
        service = state_from_request(request).pool.get_workflow_service()
        try:
            run = await service.get_run(workflow_id, run_id)
        except (WorkflowNotFoundError, ValueError):
            return h2a_error(404, "RUN_NOT_FOUND", "Workflow run not found")
        if run.workflow_id != workflow_id:
            return h2a_error(404, "RUN_NOT_FOUND", "Workflow run not found")
        if (run.app_id, run.policy_id) != (identity.app_id, identity.policy_id):
            return h2a_error(
                403, "FORBIDDEN", "the run does not act for the parent request's app and policy"
            )
        return JSONResponse(_run_payload(run))

    return router


def _run_payload(run) -> dict:
    return {
        "run_id": run.run_id,
        "workflow_id": run.workflow_id,
        "status": run.status,
        "result": run.result,
        "error": run.error,
    }


__all__ = ["bearer_token", "build_h2a_router", "h2a_error"]
