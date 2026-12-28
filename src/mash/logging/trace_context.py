"""Async-safe context for trace ID propagation."""

from __future__ import annotations

import contextvars
from contextlib import contextmanager
from typing import Any, Iterator, Optional

_trace_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "mash_trace_id",
    default=None,
)
_request_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "mash_request_id",
    default=None,
)
# The serving host's id, process-wide: one host per process, the same for
# every request it runs.
_host_id: str | None = None
_session_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "mash_session_id",
    default=None,
)
_event_session_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "mash_event_session_id",
    default=None,
)
_workflow_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "mash_workflow_id",
    default=None,
)
_workflow_run_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "mash_workflow_run_id",
    default=None,
)
_request_metadata: contextvars.ContextVar[dict[str, Any] | None] = (
    contextvars.ContextVar(
        "mash_request_metadata",
        default=None,
    )
)
_loop_index: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "mash_loop_index",
    default=None,
)


def set_trace_id(trace_id: Optional[str]) -> None:
    """Set the trace ID for the current task context."""
    _trace_id.set(trace_id)


def get_trace_id() -> Optional[str]:
    """Get the trace ID for the current task context."""
    return _trace_id.get()


def clear_trace_id() -> None:
    """Clear the trace ID for the current task context."""
    _trace_id.set(None)


def set_request_id(request_id: Optional[str]) -> None:
    """Set the request ID for the current task context."""
    _request_id.set(request_id)


def get_request_id() -> Optional[str]:
    """Get the request ID for the current task context."""
    return _request_id.get()


def clear_request_id() -> None:
    """Clear the request ID for the current task context."""
    _request_id.set(None)


@contextmanager
def bound_trace_id(trace_id: Optional[str]) -> Iterator[None]:
    """Temporarily bind a trace ID for the current task context."""
    token = _trace_id.set(trace_id)
    try:
        yield
    finally:
        _trace_id.reset(token)


@contextmanager
def bound_request_id(request_id: Optional[str]) -> Iterator[None]:
    """Temporarily bind a request ID for the current task context."""
    token = _request_id.set(request_id)
    try:
        yield
    finally:
        _request_id.reset(token)


def get_loop_index() -> Optional[int]:
    """The agent loop step the current model call belongs to, if any."""
    return _loop_index.get()


@contextmanager
def bound_loop_index(loop_index: Optional[int]) -> Iterator[None]:
    """Bind the loop step for one model call, so its stream deltas key by it."""
    token = _loop_index.set(loop_index)
    try:
        yield
    finally:
        _loop_index.reset(token)


def get_session_id() -> Optional[str]:
    """Get the session ID bound for the current task context, if any."""
    return _session_id.get()


def set_session_id(session_id: Optional[str]) -> None:
    """Set the session ID for the current task context."""
    _session_id.set(session_id)


@contextmanager
def bound_session_id(session_id: Optional[str]) -> Iterator[None]:
    """Temporarily bind the session ID for the current task context.

    Lets components that emit events out-of-band (e.g. the MCP manager) tag them
    with the request's session instead of a fixed construction-time value.
    """
    token = _session_id.set(session_id)
    try:
        yield
    finally:
        _session_id.reset(token)


def get_event_session_id() -> Optional[str]:
    """Get the session of the event that started the current request tree.

    It is the session an event was posted to (the one ``/resume`` and
    ``POST /sessions/{id}/events`` use). For a request a workflow run made, it
    is the run's origin session, and ``None`` when the run has none.
    """
    return _event_session_id.get()


@contextmanager
def bound_event_session_id(event_session_id: Optional[str]) -> Iterator[None]:
    """Temporarily bind the event session ID for the current task context."""
    token = _event_session_id.set(event_session_id)
    try:
        yield
    finally:
        _event_session_id.reset(token)


def get_host_id() -> Optional[str]:
    """The id of the host this process serves, or None outside a host."""
    return _host_id


def set_host_id(host_id: Optional[str]) -> None:
    """Record the id of the host this process serves; the host and its agent
    processes call it once when they start serving."""
    global _host_id
    _host_id = str(host_id or "").strip() or None


def get_request_metadata() -> dict[str, Any]:
    """Get the caller-supplied metadata bound for the current request, if any.

    Returns a copy of the opaque ``metadata`` object the caller attached when
    submitting the request (empty when none was supplied). Tools and other code
    running inside a request can call this to read caller context that never
    reaches the model.
    """
    value = _request_metadata.get()
    return dict(value) if value else {}


@contextmanager
def bound_request_metadata(metadata: Optional[dict[str, Any]]) -> Iterator[None]:
    """Temporarily bind caller-supplied request metadata for the current task."""
    token = _request_metadata.set(dict(metadata) if metadata else None)
    try:
        yield
    finally:
        _request_metadata.reset(token)


def get_workflow_id() -> Optional[str]:
    """Get the workflow ID bound for the current task context, if any."""
    return _workflow_id.get()


def get_workflow_run_id() -> Optional[str]:
    """Get the workflow run ID bound for the current task context, if any."""
    return _workflow_run_id.get()


@contextmanager
def bound_workflow_ids(
    workflow_id: Optional[str], workflow_run_id: Optional[str]
) -> Iterator[None]:
    """Temporarily bind the workflow id + run id for the current task context.

    Lets ``append_runtime_event`` stamp every event of a workflow-issued request
    with its originating workflow, so a run's traces are queryable by run id.
    """
    workflow_token = _workflow_id.set(workflow_id)
    run_token = _workflow_run_id.set(workflow_run_id)
    try:
        yield
    finally:
        _workflow_run_id.reset(run_token)
        _workflow_id.reset(workflow_token)
