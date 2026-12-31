"""Host.cancel_with_children: an event cancel stops its request and the running children."""

from __future__ import annotations

import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from conftest import seed_lifecycle
from mash.api import create_app
from mash.api.config import MashHostConfig
from mash.runtime import HostBuilder
from mash.runtime.events import RuntimeEvent, RuntimeEventType
from mash.testing.runtime_fixtures import build_spec


@contextmanager
def _client():
    with tempfile.TemporaryDirectory() as tmp, patch.dict(
        os.environ, {"MASH_DATA_DIR": str(Path(tmp)), "MASH_DATABASE_URL": ""}
    ):
        host = (
            HostBuilder()
            .agent(build_spec(agent_id="primary"))
            .agent(build_spec(agent_id="research"))
            .build()
        )
        app = create_app(
            host, config=MashHostConfig(runtime_database_url="postgresql://test/runtime")
        )
        with TestClient(app) as client:
            yield client


def _store(client: TestClient):
    return client.app.state.runtime_state.host.get_runtime_store()


def _append(client: TestClient, request_id: str, agent_id: str, event_type: str, **payload):
    client.portal.call(
        _store(client).append_event,
        RuntimeEvent(
            request_id=request_id,
            agent_id=agent_id,
            session_id="s-1",
            trace_id=f"trace-{request_id}",
            event_type=event_type,
            lifecycle=seed_lifecycle(event_type, payload.get("status")),
            dedupe_key=event_type,
            payload=payload,
        ),
    )


def _accept(client: TestClient, request_id: str, agent_id: str, parent: str | None = None):
    _append(
        client,
        request_id,
        agent_id,
        RuntimeEventType.INVOKE_AGENT_START.value,
        message=request_id,
        started_by="primary" if parent else "user",
        parent_request_id=parent,
    )


def _statuses(client: TestClient) -> dict[str, str]:
    records = client.portal.call(_store(client).list_session_requests, "s-1")
    return {r["request_id"]: r["status"] for r in records}


def _seed_family(client: TestClient) -> None:
    _accept(client, "parent", "primary")
    _accept(client, "child-a", "research", parent="parent")
    _accept(client, "child-b", "primary", parent="parent")
    _accept(client, "child-done", "research", parent="parent")
    _append(client, "child-done", "research", RuntimeEventType.INVOKE_AGENT_END.value, status="ok")
    _accept(client, "stranger", "research", parent="someone-else")


def _cancel(client: TestClient, agent_id: str, request_id: str) -> dict:
    host = client.app.state.runtime_state.host
    return client.portal.call(host.cancel_with_children, agent_id, request_id)


def test_a_sessions_messages_hold_their_requests() -> None:
    with _client() as client:
        _seed_family(client)

        body = client.get("/api/v1/telemetry/messages", params={"session_id": "s-1"}).json()["data"]

        family = next(m for m in body["messages"] if m["request_id"] == "parent")
        assert [(r["request_id"], r["agent_id"], r["trace_id"]) for r in family["requests"]] == [
            ("parent", "primary", "trace-parent"),
            ("child-a", "research", "trace-child-a"),
            ("child-b", "primary", "trace-child-b"),
            ("child-done", "research", "trace-child-done"),
        ]
        assert family["message"] == "parent"
        blank = client.get("/api/v1/telemetry/messages", params={"session_id": " "})
        assert blank.status_code == 400


def test_cancelling_a_parent_cancels_its_running_children() -> None:
    with _client() as client:
        _seed_family(client)

        assert _cancel(client, "primary", "parent")["status"] == "cancelled"
        assert _statuses(client) == {
            "parent": "cancelled",
            "child-a": "cancelled",
            "child-b": "cancelled",
            "child-done": "completed",
            "stranger": "running",
        }
