"""Shared helpers for Mash API route modules."""

from __future__ import annotations

import hmac
import json
from dataclasses import dataclass
from typing import Any, Optional

from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field

from mash.memory.search.service import MemorySearchService
from mash.memory.search.types import FusionWeights, RetrievalConfig
from mash.runtime import Host
from mash.memory.store import MemoryStore
from mash.runtime.client import AgentClientLike
from mash.runtime.events import RuntimeStore
from mash.policies import validate_policy_id
from mash.runtime.requests import validate_app_id

# Cookie the admin SPA sets so its same-origin API calls authenticate without
# an explicit Authorization header.
API_KEY_COOKIE = "mash_api_key"


class APIError(RuntimeError):
    """Structured API error for envelope serialization."""

    def __init__(
        self,
        *,
        code: str,
        message: str,
        status_code: int,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details or {}


@dataclass
class AppRuntimeState:
    host: Host
    eval_service: Any
    api_key: Optional[str]
    default_events_limit: int
    default_search_limit: int
    host_secret: Optional[str] = None
    # Where users reach the host; the base of sandbox links.
    public_url: str = ""
    # The OTLP exporter, when an endpoint is set and mashpy[otel] is installed.
    otel_exporter: Any = None


class CompactSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = "manual"


# The most session ids one lookup names.
SESSION_LOOKUP_MAX_IDS = 1000


class SessionLookupRequest(BaseModel):
    """``POST /agent/{agent_id}/sessions/lookup``: these sessions, most
    recently active first."""

    model_config = ConfigDict(extra="forbid")

    session_ids: list[str] = Field(max_length=SESSION_LOOKUP_MAX_IDS)
    app_id: Optional[str] = None
    limit: Optional[int] = None


class RunWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dedup_key: Optional[str] = None
    input: dict[str, Any] = Field(default_factory=dict)
    max_attempts: int = 1
    # The session to post the run's exit event to.
    origin_session_id: Optional[str] = None
    app_id: Optional[str] = None
    policy_id: Optional[str] = None


class ScheduleWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # A 5-field cron expression, in UTC.
    cron: str
    # Epoch seconds after which the schedule fires no more.
    until: Optional[float] = None
    # Start the first run at once instead of at the first cron time.
    run_now: bool = False
    dedup_key: Optional[str] = None
    input: dict[str, Any] = Field(default_factory=dict)
    max_attempts: int = 1
    # The session the schedule's reports are posted to.
    origin_session_id: Optional[str] = None
    app_id: Optional[str] = None
    policy_id: Optional[str] = None


class EditScheduleRequest(BaseModel):
    """The fields an edit changes; a field left out keeps its value."""

    model_config = ConfigDict(extra="forbid")

    # A 5-field cron expression, in UTC.
    cron: Optional[str] = None
    # Epoch seconds after which the schedule fires no more; null removes the end.
    until: Optional[float] = None
    # Replaces the input whole; the next run starts from it.
    input: Optional[dict[str, Any]] = None
    max_attempts: Optional[int] = None


class CommandEventIngest(BaseModel):
    """One CLI command lifecycle event shipped from the REPL."""

    agent_id: str
    event_type: str
    session_id: Optional[str] = None
    command_name: Optional[str] = None
    args: Optional[str] = None
    duration_ms: Optional[int] = None
    error: Optional[str] = None
    trace_id: Optional[str] = None
    ts: Optional[float] = None


def success(data: Any) -> dict[str, Any]:
    return {"data": data}


def error_payload(
    code: str,
    message: str,
    details: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "details": details or {}}}


def state_from_request(request: Request) -> AppRuntimeState:
    state = getattr(request.app.state, "runtime_state", None)
    if state is None:
        raise APIError(
            code="RUNTIME_NOT_READY",
            message="runtime is not initialized",
            status_code=503,
        )
    return state


def normalize_optional_text(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    text = value.strip()
    return text or None


def require_session_id(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise APIError(code="INVALID_REQUEST", message="session_id is required", status_code=400)
    return text


def require_app_id(value: str) -> str:
    try:
        return validate_app_id(value)
    except ValueError as exc:
        raise APIError(code="INVALID_APP_ID", message=str(exc), status_code=400) from exc


def require_policy_id(value: str) -> str:
    try:
        return validate_policy_id(value)
    except ValueError as exc:
        raise APIError(code="INVALID_POLICY_ID", message=str(exc), status_code=400) from exc


def require_trace_id(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise APIError(code="INVALID_REQUEST", message="trace_id is required", status_code=400)
    return text


def require_agent_id(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise APIError(code="INVALID_REQUEST", message="agent_id is required", status_code=400)
    return text


def parse_limit(raw: Optional[int], *, default: int, max_value: int) -> int:
    if raw is None:
        return default
    return max(1, min(int(raw), max_value))


def build_runtime_event_sse_payload(
    event_name: str, payload: Any, *, seq: Optional[int] = None
) -> str:
    """One SSE frame; ``seq`` becomes its ``id:`` line, the reader's cursor."""
    data = json.dumps(payload, ensure_ascii=True)
    id_line = f"id: {seq}\n" if seq is not None else ""
    return f"{id_line}event: {event_name}\ndata: {data}\n\n"


def get_client(request: Request, agent_id: str) -> AgentClientLike:
    state = state_from_request(request)
    try:
        return state.host.get_client(agent_id.strip())
    except ValueError as exc:
        raise APIError(code="AGENT_NOT_FOUND", message=str(exc), status_code=404) from exc


def get_runtime_store(request: Request, agent_id: str) -> RuntimeStore:
    """The host's shared runtime store, after checking ``agent_id`` is registered."""
    state = state_from_request(request)
    try:
        state.host.require_agent(agent_id)
    except ValueError as exc:
        raise APIError(code="AGENT_NOT_FOUND", message=str(exc), status_code=404) from exc
    store = state.host.get_runtime_store()
    if store is None:
        raise APIError(code="RUNTIME_UNAVAILABLE", message="host is not started", status_code=503)
    return store


def get_workflow_service(request: Request):
    state = state_from_request(request)
    return state.host.get_workflow_service()


def get_eval_service(request: Request):
    state = state_from_request(request)
    if state.eval_service is None:
        raise APIError(
            code="EVALS_NOT_AVAILABLE",
            message="evals require MASH_DATABASE_URL to be configured",
            status_code=503,
        )
    return state.eval_service


def telemetry_event_source() -> str:
    return "runtime_event_log"


def build_memory_search_service(memory_store: MemoryStore) -> MemorySearchService:
    return MemorySearchService(
        memory_store,
        retrieval_config=RetrievalConfig(enable_keyword=True, enable_semantic=False),
        fusion_weights=FusionWeights(keyword_weight=1.0, semantic_weight=0.0),
    )


def api_key_from_request(request: Request) -> Optional[str]:
    header_token: Optional[str] = None
    auth_header = request.headers.get("authorization")
    if isinstance(auth_header, str) and auth_header.lower().startswith("bearer "):
        header_token = auth_header[7:].strip() or None

    x_api_key = normalize_optional_text(request.headers.get("x-api-key"))
    cookie_api_key = normalize_optional_text(request.cookies.get(API_KEY_COOKIE))
    return header_token or x_api_key or cookie_api_key


def api_key_matches(provided: Optional[str], expected: str) -> bool:
    """Whether ``provided`` is the host's API key, compared in constant time."""
    if provided is None:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))
