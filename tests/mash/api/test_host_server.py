"""Integration tests for the public host API over hosted runtimes."""

# Tests seed the in-memory store fakes through their private state.
# pylint: disable=protected-access

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel
import pytest

from mash.api import MashHostConfig, create_app
from mash.api.admin_ui import get_admin_static_dir
from mash.api.routes.common import API_KEY_COOKIE
from mash.runtime import HostBuilder
from mash.runtime.events import RuntimeEvent, RuntimeEventType
from mash.testing.runtime_fixtures import (
    DEFAULT_POLICY,
    RoutingLLMProvider,
    build_spec,
    metadata,
    patch_companion_llm,
)
from mash.workflows.runs import run_session_id
from mash.workflows import AgentStep, CodeStep, StepContext, WorkflowSpec
from mash.workflows.store import WorkflowRunRecord, WorkflowStepEventRecord
from mash.workflows.engine import WorkflowRunner


class ChangelogInput(BaseModel):
    target_agent_id: str | None = None
    count: int = 1


class DoublerInput(BaseModel):
    n: int


class DoublerOutput(BaseModel):
    n: int
    doubled: int


def _double_code_step(inp: DoublerInput, _ctx: StepContext) -> DoublerOutput:
    return DoublerOutput(n=inp.n, doubled=inp.n * 2)


def _hold_runs():
    """Record started workflow runs instead of executing them."""
    started: list[Any] = []

    async def _record(_runner: Any, run: Any) -> None:
        started.append(run)

    holder = patch.object(WorkflowRunner, "start", _record)
    holder.started = started  # type: ignore[attr-defined]
    return holder


MASHER_WORKFLOW_IDS = [
    "gen-synthetic-evals",
    "run-experiment",
]


@pytest.fixture(autouse=True)
def _stub_eval_agent_llms():
    """Keep API tests independent from developer and CI provider credentials."""
    with patch(
        "mash.agents.masher.spec.EvalAgentSpec.build_llm",
        side_effect=lambda: build_spec(
            agent_id="eval-agent", response_text="{}"
        ).build_llm(),
    ), patch(
        "mash.agents.masher.spec.EvalJudgeAgentSpec.build_llm",
        side_effect=lambda: build_spec(
            agent_id="eval-judge-agent", response_text="{}"
        ).build_llm(),
    ), patch_companion_llm(RoutingLLMProvider("primary")):
        yield


def _runtime_state(client: TestClient) -> Any:
    """The app is a FastAPI instance; TestClient types it as a bare ASGI callable."""
    return cast(FastAPI, client.app).state.runtime_state


class _DigestIn(BaseModel):
    topic: str = "news"


class _DigestOut(BaseModel):
    summary: str
    notify: bool


def _digest_workflow() -> WorkflowSpec:
    def _summarize(inp: _DigestIn, ctx: StepContext) -> _DigestOut:
        return _DigestOut(summary=f"{inp.topic} digest", notify=True)

    return WorkflowSpec(
        workflow_id="digest",
        input_model=_DigestIn,
        steps=[CodeStep(step_id="summarize", run=_summarize, input=_DigestIn, output=_DigestOut)],
    )


@contextmanager
def _build_test_client(
    root: Path,
    *,
    api_key: str | None = None,
    workflow_enabled: bool = False,
    evals: bool = False,
    workflow_response_text: str = '{"last_run_ts":"2026-05-14T00:00:00Z"}',
    digest: bool = False,
):
    with patch.dict(
        os.environ,
        {
            "MASH_DATA_DIR": str(root),
            "MASH_DATABASE_URL": "",
        },
    ):
        builder = (
            HostBuilder()
            .agent(
                build_spec(agent_id="primary", response_text="primary-ok"),
                metadata=metadata(),
            )
            .agent(
                build_spec(
                    agent_id="research",
                    response_text="research-ok",
                ),
                metadata=metadata(),
            )
        )
        if workflow_enabled:
            changelog_spec = build_spec(
                agent_id="changelog-agent",
                response_text=workflow_response_text,
            )
            builder = (
                builder.workflow(
                    WorkflowSpec(
                        workflow_id="changelog",
                        input_model=ChangelogInput,
                        steps=[
                            AgentStep(
                                step_id="scan-codebase-and-append-changelog",
                                agent_spec=changelog_spec,
                                output={"type": "object"},
                            )
                        ],
                    )
                )
            )
        if digest:
            builder = builder.workflow(_digest_workflow())
        if evals:
            builder = builder.enable_evals()
        host = builder.build()
        app = create_app(
            host,
            config=MashHostConfig(
                runtime_database_url="postgresql://test/runtime",
                api_key=api_key,
            ),
        )
        with TestClient(app) as client:
            yield client


def _save_workflow_turn(
    client: TestClient,
    *,
    run_id: str,
    user_message: str = "workflow input",
    agent_response: str = '{"status":"ok"}',
) -> str:
    memory_store = _runtime_state(client).host.get_memory_store("changelog-agent")
    turn_id = f"trace-{run_id.replace(':', '-')}"
    asyncio.run(
        memory_store.append_entry(
            trace_id=turn_id,
            session_id=f"session-{run_id.replace(':', '-')}",
            agent_id="changelog-agent",
            user_message=user_message,
            agent_response=agent_response,
            signals={},
            context_tokens=0,
            workflow_id="changelog",
            workflow_run_id=run_id,
            task_id="scan-codebase-and-append-changelog",
        )
    )
    return turn_id


def test_health_and_agent_contract() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, evals=True) as client:
            admin = client.get("/admin")
            assert admin.status_code == 200
            assert "text/html" in admin.headers["content-type"]

            health = client.get("/api/v1/health")
            assert health.status_code == 200
            payload = health.json()["data"]
            assert payload["service"] == "mash-api"
            assert len(payload["deployment"]["agents"]) == 6
            host = payload["deployment"]["host"]
            # The id is this boot's, internal and generated.
            assert host["host_id"]
            assert host["agents"] == ["primary", "research", "workflow-manager"]
            assert host["workflows"] == MASHER_WORKFLOW_IDS

            agents = client.get("/api/v1/agent")
            assert agents.status_code == 200
            assert len(agents.json()["data"]["agents"]) == 6
            assert {
                item["agent_id"] for item in agents.json()["data"]["agents"]
            } == {
                "primary", "research", "eval-agent", "eval-judge-agent", "workflow-manager",
                "companion",
            }

            static_dir = get_admin_static_dir()
            asset_paths = sorted(
                path.relative_to(static_dir).as_posix()
                for path in (static_dir / "assets").iterdir()
            )
            assert asset_paths

            asset = client.get(f"/admin/{asset_paths[0]}")
            assert asset.status_code == 200

            spa = client.get("/admin/logs")
            assert spa.status_code == 200
            assert "text/html" in spa.headers["content-type"]


def test_host_route_describes_the_members() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root) as client:
            described = client.get("/api/v1/host")
            assert described.status_code == 200
            payload = described.json()["data"]
            assert payload["host_id"]
            assert [item["agent_id"] for item in payload["agents"]] == [
                "primary", "research", "workflow-manager"
            ]
            assert payload["agents"][1]["metadata"]["display_name"] == "Research"
            assert payload["workflows"] == []

            # No route defines a host: the deploy is the host.
            assert client.put("/api/v1/hosts/solo", json={"agents": ["research"]}).status_code in (
                404,
                405,
            )


def test_host_snapshot_route_returns_live_members_and_specs() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root) as client:
            response = client.get("/api/v1/host/snapshot")
            assert response.status_code == 200
            payload = response.json()["data"]
            composition = payload["host_composition"]
            assert composition["agents"] == ["primary", "research", "workflow-manager"]
            assert composition["workflows"] == []
            assert set(payload["agent_spec_snapshot"]) == {
                "companion", "primary", "research", "workflow-manager"
            }


def test_the_hosts_workflows_are_the_ones_it_registered() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, workflow_enabled=True, evals=True) as client:
            listed = client.get("/api/v1/workflow")
            assert listed.status_code == 200
            assert [
                workflow["workflow_id"] for workflow in listed.json()["data"]["workflows"]
            ] == [*MASHER_WORKFLOW_IDS, "changelog"]
            members = client.get("/api/v1/host").json()["data"]["workflows"]
            assert members == [*MASHER_WORKFLOW_IDS, "changelog"]


def test_an_event_runs_on_the_companion_and_streams_from_it() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root) as client:
            request_id = _send(client, "s-host-1", "hello")
            payload = _collect_terminal_response(client, "companion", request_id)
            assert payload["response"]["text"] == "primary-ok"


def test_agent_scoped_session_routes() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root) as client:
            request_id = _send(client, "s1", "hello")
            payload = _collect_terminal_response(client, "companion", request_id)
            assert payload["response"]["text"] == "primary-ok"
            _collect_terminal_response(client, "companion", _send(client, "s2", "again"))

            sessions = client.get("/api/v1/agent/companion/sessions")
            assert sessions.status_code == 200
            listed = sessions.json()["data"]
            assert [s["session_id"] for s in listed["sessions"]] == ["s2", "s1"]
            assert listed["sessions"][1]["turn_count"] == 1
            assert listed["limit"] == 50
            newest = client.get("/api/v1/agent/companion/sessions", params={"limit": 1})
            assert [s["session_id"] for s in newest.json()["data"]["sessions"]] == ["s2"]
            # The companion's sessions are its conversations, counted over the
            # board's entries, whichever agent wrote them. Each row carries the session's first message, and app_id keeps
            # only the sessions with that app's turns.
            assert [s["first_message"] for s in listed["sessions"]] == ["again", "hello"]
            _collect_terminal_response(client, "companion", _send(client, "s3", "mine", app_id="app-2"))
            mine = client.get("/api/v1/agent/companion/sessions", params={"app_id": "app-2"})
            assert [s["session_id"] for s in mine.json()["data"]["sessions"]] == ["s3"]
            theirs = client.get("/api/v1/agent/companion/sessions", params={"app_id": "app-1"})
            assert [s["session_id"] for s in theirs.json()["data"]["sessions"]] == ["s2", "s1"]
            # A lookup lists the sessions the caller names, most recent first.
            named = client.post(
                "/api/v1/agent/companion/sessions/lookup",
                json={"session_ids": ["s1", "s3", "nope"], "app_id": "app-1"},
            )
            assert named.status_code == 200
            assert [s["session_id"] for s in named.json()["data"]["sessions"]] == ["s1"]
            both = client.post(
                "/api/v1/agent/companion/sessions/lookup",
                json={"session_ids": ["s1", "s3"], "limit": 1},
            )
            assert [s["session_id"] for s in both.json()["data"]["sessions"]] == ["s3"]
            bad = client.post(
                "/api/v1/agent/companion/sessions/lookup", json={"session_ids": ["a b"]}
            )
            assert bad.status_code == 400
            assert bad.json()["error"]["code"] == "INVALID_REQUEST"

            # A conversation's entries come from the board, whichever agent
            # wrote them; the companion's history is only its own turns.
            entries = client.get("/api/v1/sessions/s1/board/entries")
            assert entries.status_code == 200
            [entry] = entries.json()["data"]["entries"]
            assert (entry["seq"], entry["author"], entry["kind"], entry["user_message"]) == (
                1, "primary", "turn", "hello",
            )
            assert entry["board_tokens"] == entry["tokens"] > 0
            history = client.get("/api/v1/agent/companion/sessions/s1/history")
            assert history.json()["data"]["turns"] == []

            board = client.get("/api/v1/sessions/s1/board").json()["data"]
            assert board["board_tokens"] == entry["tokens"]
            assert board["threshold"] == 100_000
            assert board["headroom"] == 100_000 - entry["tokens"]
            assert (board["last_seq"], board["entries_since_summary"]) == (1, 1)
            assert board["last_summary"] is None
            assert board["by_author"] == [
                {"author": "primary", "kind": "agent", "entries": 1,
                 "tokens": entry["tokens"], "largest": entry["tokens"], "share": 1.0},
            ]


def test_an_events_structured_output_reaches_its_response() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with patch.dict(
            os.environ,
            {
                "MASH_DATA_DIR": str(root),
                "MASH_DATABASE_URL": "",
            },
        ), patch_companion_llm(RoutingLLMProvider("primary")):
            host = (
                HostBuilder()
                .agent(build_spec(agent_id="primary", response_text='{"ok":true}'), metadata=metadata())
                .build()
            )
            app = create_app(
                host,
                config=MashHostConfig(
                    runtime_database_url="postgresql://test/runtime",
                ),
            )
            with TestClient(app) as client:
                request_id = _send(
                    client,
                    "s1",
                    "hello",
                    structured_output={
                        "title": "Result",
                        "type": "object",
                        "properties": {"ok": {"type": "boolean"}},
                        "required": ["ok"],
                        "additionalProperties": False,
                    },
                )
                payload = _collect_terminal_response(client, "companion", request_id)
                assert payload["response"]["structured_output"] == {"ok": True}


def test_session_signals_route_returns_definitions_and_turn_rows() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root) as client:
            first_payload = _collect_terminal_response(client, "companion", _send(client, "s1", "hello"))
            second_payload = _collect_terminal_response(
                client, "companion", _send(client, "s1", "hello again")
            )

            response = client.get("/api/v1/agent/primary/sessions/s1/signals")
            assert response.status_code == 200
            payload = response.json()["data"]
            assert payload["agent_id"] == "primary"
            assert payload["session_id"] == "s1"
            assert set(payload["definitions"].keys()) == {"unused_tools", "unused_tool_tokens"}
            assert payload["definitions"]["unused_tools"]["value_type"] == "string_list"
            assert payload["definitions"]["unused_tool_tokens"]["computed_at"] == "turn_complete"
            assert [turn["trace_id"] for turn in payload["turns"]] == [
                first_payload["trace_id"],
                second_payload["trace_id"],
            ]
            assert "unused_tools" in payload["turns"][0]["signals"]
            assert "unused_tool_tokens" in payload["turns"][0]["signals"]

            limited = client.get("/api/v1/agent/primary/sessions/s1/signals", params={"limit": 1})
            assert limited.status_code == 200
            limited_payload = limited.json()["data"]
            assert [turn["trace_id"] for turn in limited_payload["turns"]] == [
                second_payload["trace_id"]
            ]


def test_session_signals_route_returns_definitions_for_empty_session() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root) as client:
            response = client.get("/api/v1/agent/primary/sessions/missing/signals")
            assert response.status_code == 200
            payload = response.json()["data"]
            assert payload["agent_id"] == "primary"
            assert payload["session_id"] == "missing"
            assert set(payload["definitions"].keys()) == {"unused_tools", "unused_tool_tokens"}
            assert payload["turns"] == []


def test_session_signals_route_rejects_blank_session_id() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root) as client:
            response = client.get("/api/v1/agent/primary/sessions/%20/signals")
            assert response.status_code == 400
            payload = response.json()["error"]
            assert payload["code"] == "INVALID_REQUEST"
            assert payload["message"] == "session_id is required"


def test_session_signals_route_returns_not_found_for_unknown_agent() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root) as client:
            response = client.get("/api/v1/agent/missing/sessions/s1/signals")
            assert response.status_code == 404
            payload = response.json()["error"]
            assert payload["code"] == "AGENT_NOT_FOUND"


def test_invoke_route_is_removed() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root) as client:
            response = client.post(
                "/api/v1/agent/primary/invoke",
                json={"message": "hello", "session_id": "s1", "app_id": "app-1", "policy_id": "p-1"},
            )
            assert response.status_code == 404


def test_request_submit_and_write_routes_are_gone() -> None:
    """Every input is an event: nothing starts or revives a request outside a session queue."""
    with tempfile.TemporaryDirectory() as tmp:
        with _build_test_client(Path(tmp)) as client:
            body = {"message": "hello", "session_id": "s1", "app_id": "app-1", "policy_id": "p-1"}
            for path in (
                "/api/v1/hosts/assistant/request",
                "/api/v1/agent/primary/request",
                "/api/v1/agent/primary/request/r-1/interaction",
                "/api/v1/agent/primary/request/r-1/resume",
                "/api/v1/agent/primary/request/r-1/cancel",
                "/api/v1/agent/primary/request/r-1/rerun",
                "/api/v1/agent/primary/trace/t-1/cancel",
                "/api/v1/agent/primary/trace/t-1/resume",
                "/api/v1/agent/primary/trace/t-1/rerun",
            ):
                assert client.post(path, json=body).status_code in (404, 405), path


def test_removed_session_state_routes_return_not_found() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root) as client:
            assert (
                client.get("/api/v1/agent/primary/sessions/s1/preferences").status_code
                == 404
            )
            assert (
                client.put(
                    "/api/v1/agent/primary/sessions/s1/preferences",
                    json={"preferences": {"tone": "brief"}},
                ).status_code
                == 404
            )
            assert (
                client.get("/api/v1/agent/primary/sessions/s1/app-data").status_code
                == 404
            )
            assert (
                client.get("/api/v1/agent/primary/sessions/s1/app-data/key").status_code
                == 404
            )
            assert (
                client.put(
                    "/api/v1/agent/primary/sessions/s1/app-data/key",
                    json={"value": "x"},
                ).status_code
                == 404
            )
            assert (
                client.delete("/api/v1/agent/primary/sessions/s1/app-data/key").status_code
                == 404
            )


def test_async_request_stream_and_auth() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, api_key="secret") as client:
            unauthorized = client.get("/api/v1/health")
            assert unauthorized.status_code == 401

            headers = {"Authorization": "Bearer secret"}
            request_id = _send(client, "s1", "hello", headers=headers)

            with client.stream(
                "GET",
                f"/api/v1/agent/companion/request/{request_id}/events",
                headers=headers,
            ) as stream:
                assert stream.status_code == 200
                names: list[str] = []
                current_event = None
                for line in stream.iter_lines():
                    if not line:
                        continue
                    text = line if isinstance(line, str) else line.decode("utf-8")
                    if text.startswith("event:"):
                        current_event = text.split(":", 1)[1].strip()
                    if text.startswith("data:") and current_event:
                        names.append(current_event)
                        if current_event in {"request.completed", "request.error"}:
                            break
                assert "request.accepted" in names
                assert names[-1] == "request.completed"


def _read_sse(stream) -> list[tuple[int | None, str]]:
    """(id, event name) for each frame of an events stream, to its terminal frame."""
    frames: list[tuple[int | None, str]] = []
    seq: int | None = None
    name = None
    for line in stream.iter_lines():
        text = line if isinstance(line, str) else line.decode("utf-8")
        if text.startswith("id:"):
            seq = int(text.split(":", 1)[1].strip())
        elif text.startswith("event:"):
            name = text.split(":", 1)[1].strip()
        elif text.startswith("data:") and name:
            frames.append((seq, name))
            if name in {"request.completed", "request.error", "request.cancelled"}:
                break
            seq, name = None, None
    return frames


def test_request_events_carry_ids_and_start_after_a_cursor() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        with _build_test_client(Path(tmp)) as client:
            request_id = _send(client, "s1", "hello")
            url = f"/api/v1/agent/companion/request/{request_id}/events"

            with client.stream("GET", url) as stream:
                frames = _read_sse(stream)
            ids = [seq for seq, _ in frames]
            assert frames[-1][1] == "request.completed"
            assert all(isinstance(seq, int) for seq in ids)
            assert ids == sorted(set(ids))
            assert len(frames) >= 3

            # A reader that has the first two events gets the rest, once.
            with client.stream("GET", url, params={"after": ids[1]}) as stream:
                rest = _read_sse(stream)
            assert rest == frames[2:]

            # The last event's seq as the cursor: nothing is left to send.
            with client.stream("GET", url, params={"after": ids[-1]}) as stream:
                assert _read_sse(stream) == []

            assert client.get(url, params={"after": -1}).status_code == 422


def test_admin_ui_never_hands_out_the_api_key() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, api_key="secret") as client:
            admin = client.get("/admin")
            assert admin.status_code == 200
            assert "set-cookie" not in admin.headers
            assert client.get("/admin/logs").headers.get("set-cookie") is None
            assert client.cookies.get(API_KEY_COOKIE) is None
            assert client.get("/api/v1/health").status_code == 401


def test_admin_session_checks_the_key_before_setting_the_cookie() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, api_key="secret") as client:
            wrong = client.post("/admin/session", json={"api_key": "guess"})
            assert wrong.status_code == 401
            assert wrong.json()["error"]["code"] == "UNAUTHORIZED"
            assert client.cookies.get(API_KEY_COOKIE) is None

            signed_in = client.post("/admin/session", json={"api_key": "secret"})
            assert signed_in.status_code == 200
            cookie = signed_in.headers["set-cookie"]
            assert "HttpOnly" in cookie
            assert "SameSite=strict" in cookie
            assert "Path=/api/v1" in cookie
            assert "Secure" not in cookie
            assert client.get("/api/v1/health").status_code == 200


def test_admin_session_cookie_is_secure_over_https() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, api_key="secret") as client:
            signed_in = client.post(
                "https://testserver/admin/session", json={"api_key": "secret"}
            )
            assert signed_in.status_code == 200
            assert "Secure" in signed_in.headers["set-cookie"]


def test_admin_session_without_a_configured_key_sets_no_cookie() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root) as client:
            signed_in = client.post("/admin/session", json={"api_key": "anything"})
            assert signed_in.status_code == 200
            assert "set-cookie" not in signed_in.headers


def test_api_key_is_checked_on_every_credential() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, api_key="secret") as client:
            for headers in (
                {"Authorization": "Bearer nope"},
                {"X-API-Key": "nope"},
                {"Cookie": f"{API_KEY_COOKIE}=nope"},
            ):
                assert client.get("/api/v1/health", headers=headers).status_code == 401
            for headers in (
                {"Authorization": "Bearer secret"},
                {"X-API-Key": "secret"},
            ):
                assert client.get("/api/v1/health", headers=headers).status_code == 200


def test_an_api_body_over_the_cap_is_refused_before_auth() -> None:
    from mash.api.middleware import MAX_API_BODY_BYTES

    assert MAX_API_BODY_BYTES == 4 * 1024 * 1024
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, api_key="secret") as client:
            url = "/api/v1/agent/changelog-agent/request"
            big = b"x" * (MAX_API_BODY_BYTES + 1)

            declared = client.post(url, content=big, headers={"Content-Type": "application/json"})
            assert declared.status_code == 413
            assert declared.json()["error"]["code"] == "BODY_TOO_LARGE"

            chunked = client.post(
                url,
                content=iter([big[: MAX_API_BODY_BYTES // 2], big[MAX_API_BODY_BYTES // 2 :]]),
                headers={"Content-Type": "application/json"},
            )
            assert chunked.status_code == 413

            at_cap = client.post(
                url,
                content=b"x" * MAX_API_BODY_BYTES,
                headers={"Content-Type": "application/json"},
            )
            assert at_cap.status_code != 413


def test_an_admin_sign_in_body_over_the_cap_is_refused() -> None:
    from mash.api.middleware import MAX_API_BODY_BYTES

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, api_key="secret") as client:
            resp = client.post(
                "/admin/session",
                content=b"x" * (MAX_API_BODY_BYTES + 1),
                headers={"Content-Type": "application/json"},
            )
            assert resp.status_code == 413
            assert resp.json()["error"]["code"] == "BODY_TOO_LARGE"


def test_a_chunked_api_body_under_the_cap_reaches_the_route() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, api_key="secret") as client:
            body = json.dumps({"agent_id": "changelog-agent", "message": "hi"}).encode()
            resp = client.post(
                "/api/v1/feedback",
                content=iter([body[:5], body[5:]]),
                headers={"Content-Type": "application/json", "X-API-Key": "secret"},
            )
            assert resp.status_code != 413
            assert resp.status_code != 500


def test_api_docs_require_the_api_key() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, api_key="secret") as client:
            for path in ("/docs", "/redoc", "/openapi.json"):
                assert client.get(path).status_code == 404
            for path in ("/api/v1/docs", "/api/v1/openapi.json"):
                assert client.get(path).status_code == 401
                assert client.get(path, headers={"X-API-Key": "secret"}).status_code == 200
            spec = client.get("/api/v1/openapi.json", headers={"X-API-Key": "secret"}).json()
            assert "/api/v1/health" in spec["paths"]
            assert "/api/v1/openapi.json" in client.get(
                "/api/v1/docs", headers={"X-API-Key": "secret"}
            ).text
            assert client.get("/").json()["api"]["docs"] == "/api/v1/docs"


def test_admin_pages_forbid_framing_and_foreign_scripts() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, api_key="secret") as client:
            for path in ("/admin", "/admin/logs"):
                headers = client.get(path).headers
                assert headers["x-frame-options"] == "DENY"
                assert headers["x-content-type-options"] == "nosniff"
                csp = headers["content-security-policy"]
                assert "frame-ancestors 'none'" in csp
                assert "script-src 'self'" in csp


def test_telemetry_events_filter_by_agent() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root) as client:
            request_id = _send(client, "s-1", "hello")
            payload = _collect_terminal_response(client, "companion", request_id)
            assert payload["response"]["text"] == "primary-ok"
            events = client.get("/api/v1/telemetry/events?agent_id=companion")
            assert events.status_code == 200
            payload = events.json()["data"]
            assert any(event["event_type"] == "invoke_agent.start" for event in payload["events"])
            assert payload["source"] == "runtime_event_log"


def _accepted_payload(client, request_id: str) -> dict[str, Any]:
    store = client.app.state.runtime_state.host.get_runtime_store()
    events = client.portal.call(store.list_request_events, request_id)
    return next(e.payload for e in events if e.event_type == "invoke_agent.start")


def test_an_event_carries_its_posters_traceparent_to_the_request() -> None:
    traceparent = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
    with tempfile.TemporaryDirectory() as tmp:
        with _build_test_client(Path(tmp)) as client:
            headers = {"traceparent": traceparent, "tracestate": "vendor=1"}
            request_id = _send(client, "s-tp", "hello", headers=headers)
            _collect_terminal_response(client, "companion", request_id)
            payload = _accepted_payload(client, request_id)
            assert payload["traceparent"] == traceparent
            assert payload["tracestate"] == "vendor=1"

            # An invalid header is dropped; the request starts its own trace.
            invalid = {"traceparent": "not-a-traceparent", "tracestate": "vendor=1"}
            invalid_id = _send(client, "s-tp2", "hello", headers=invalid)
            _collect_terminal_response(client, "companion", invalid_id)
            payload = _accepted_payload(client, invalid_id)
            assert "traceparent" not in payload
            assert "tracestate" not in payload


def test_trace_analysis_returns_the_projection() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        with _build_test_client(Path(tmp)) as client:
            request_id = _send(client, "s-proj", "hello")
            _collect_terminal_response(client, "companion", request_id)
            store = client.app.state.runtime_state.host.get_runtime_store()
            events = client.portal.call(store.list_request_events, request_id)
            trace_id = events[0].trace_id

            response = client.get(
                "/api/v1/telemetry/trace/analysis",
                params={"agent_id": "companion", "session_id": "s-proj", "trace_id": trace_id},
            )
            assert response.status_code == 200, response.text
            data = response.json()["data"]
            root = data["projection"]["root"]
            assert root["name"] == "invoke_agent companion"
            assert root["attributes"]["gen_ai.agent.id"] == "companion"
            assert data["status"] == "completed"
            assert data["request_id"] == request_id
            names = {child["name"] for child in root["children"]}
            assert {"mash.cold_start", "mash.context_load", "mash.step 0"} <= names


def test_telemetry_sessions_rollup_from_events() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root) as client:
            request_id = _send(client, "s-roll", "hello")
            _collect_terminal_response(client, "companion", request_id)

            listed = client.get("/api/v1/telemetry/sessions")
            assert listed.status_code == 200
            sessions = listed.json()["data"]["sessions"]
            rolled = next(s for s in sessions if s["session_id"] == "s-roll")
            assert rolled["owner_agent_id"] == "companion"
            assert rolled["trace_count"] >= 1
            assert "started_at" in rolled and "total_tokens" in rolled

            # The session total equals the sum of its traces' token totals.
            traces = client.get(
                "/api/v1/telemetry/traces?session_id=s-roll&limit=100"
            ).json()["data"]["traces"]
            assert traces and all("total_tokens" in t for t in traces)
            assert sum(t["total_tokens"] for t in traces) == rolled["total_tokens"]

            # A finished request's trace reports completed status, and the
            # list filters by it.
            assert all(t["status"] == "completed" for t in traces)
            filtered = client.get(
                "/api/v1/telemetry/traces?session_id=s-roll&status=completed&limit=100"
            ).json()["data"]["traces"]
            assert [t["trace_id"] for t in filtered] == [t["trace_id"] for t in traces]
            errored = client.get(
                "/api/v1/telemetry/traces?session_id=s-roll&status=error&limit=100"
            ).json()["data"]["traces"]
            assert errored == []
            invalid = client.get(
                "/api/v1/telemetry/traces?session_id=s-roll&status=bogus"
            )
            assert invalid.status_code == 400
            assert invalid.json()["error"]["code"] == "INVALID_STATUS"

            # /session (get_session) reports the same event-log total.
            info = client.get("/api/v1/agent/companion/sessions/s-roll").json()["data"]
            assert info["total_tokens"] == rolled["total_tokens"]

            # Agent filter matches sessions the agent participated in.
            scoped = client.get("/api/v1/telemetry/sessions?agent_id=primary")
            assert scoped.status_code == 200
            assert all(
                "primary" in s["agent_ids"]
                for s in scoped.json()["data"]["sessions"]
            )
            none = client.get("/api/v1/telemetry/sessions?agent_id=nonexistent")
            assert none.json()["data"]["sessions"] == []
            assert none.json()["data"]["total"] == 0


def test_telemetry_sessions_participant_and_workflow_filters() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root) as client:
            # The companion owns the session; research participates as a subagent.
            request_id = _send(client, "s-multi", "hello")
            _collect_terminal_response(client, "companion", request_id)

            store = _runtime_state(client).host.get_runtime_store()
            asyncio.run(
                store.append_event(
                    RuntimeEvent(
                        event_id=0,
                        request_id=None,
                        request_seq=None,
                        trace_id="t-sub",
                        agent_id="research",
                        session_id="s-multi",
                        host_id="assistant",
                        workflow_id="changelog",
                        workflow_run_id="run-1",
                        event_type=RuntimeEventType.CHAT_END.value,
                        loop_index=None,
                        step_key=None,
                        dedupe_key=None,
                        payload={"token_usage": {"input": 5, "output": 7}},
                        created_at=9_999_999_999.0,
                    )
                )
            )

            # The session is owned by the companion but research participated, so
            # filtering by research must still return it.
            scoped = client.get("/api/v1/telemetry/sessions?agent_id=research")
            data = scoped.json()["data"]
            assert [s["session_id"] for s in data["sessions"]] == ["s-multi"]
            assert data["sessions"][0]["owner_agent_id"] == "companion"
            assert "research" in data["sessions"][0]["agent_ids"]
            assert data["total"] == 1

            # Workflow filter matches sessions where the workflow ran.
            by_workflow = client.get(
                "/api/v1/telemetry/sessions?workflow_id=changelog"
            )
            wf_data = by_workflow.json()["data"]
            assert [s["session_id"] for s in wf_data["sessions"]] == ["s-multi"]
            assert wf_data["total"] == 1
            no_wf = client.get("/api/v1/telemetry/sessions?workflow_id=absent")
            assert no_wf.json()["data"]["sessions"] == []

            # Unfiltered listing reports the full count alongside the page.
            listed = client.get("/api/v1/telemetry/sessions")
            assert listed.json()["data"]["total"] == len(
                listed.json()["data"]["sessions"]
            )


def test_command_events_ingest_and_list_round_trip() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root) as client:
            start = client.post(
                "/api/v1/telemetry/command-events",
                json={
                    "agent_id": "primary",
                    "event_type": "command.start",
                    "session_id": "s-1",
                    "command_name": "/help",
                    "args": "topics",
                },
            )
            assert start.status_code == 200
            done = client.post(
                "/api/v1/telemetry/command-events",
                json={
                    "agent_id": "primary",
                    "event_type": "command.complete",
                    "session_id": "s-1",
                    "command_name": "/help",
                    "duration_ms": 12,
                },
            )
            assert done.status_code == 200

            listed = client.get(
                "/api/v1/telemetry/command-events?agent_id=primary&session_id=s-1"
            )
            assert listed.status_code == 200
            events = listed.json()["data"]["events"]
            assert [e["event_type"] for e in events] == [
                "command.start",
                "command.complete",
            ]
            assert events[0]["payload"]["command_name"] == "/help"
            assert events[0]["payload"]["args"] == "topics"
            assert events[1]["payload"]["duration_ms"] == 12

            # Command events must not leak into the generic event feed's
            # reasoning, but they share the store — the prefix filter scopes them.
            bad = client.post(
                "/api/v1/telemetry/command-events",
                json={"agent_id": "primary", "event_type": "agent.run.start"},
            )
            assert bad.status_code == 400


def test_feedback_submit_and_list_round_trip() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root) as client:
            submitted = client.post(
                "/api/v1/feedback",
                json={
                    "agent_id": "primary",
                    "message": "the trace output is hard to read",
                    "session_id": "s-1",
                    "request_id": "r-9",
                },
            )
            assert submitted.status_code == 200
            stored = submitted.json()["data"]["feedback"]
            assert stored["feedback_id"] > 0
            assert stored["feedback_type"] == "text"

            listed = client.get("/api/v1/feedback?agent_id=primary&after=0")
            assert listed.status_code == 200
            payload = listed.json()["data"]
            assert payload["after"] == 0
            messages = [item["message"] for item in payload["feedback"]]
            assert "the trace output is hard to read" in messages

            matched = client.get("/api/v1/feedback?agent_id=primary&after=0&q=trace")
            assert matched.status_code == 200
            assert len(matched.json()["data"]["feedback"]) == 1

            missing = client.get("/api/v1/feedback?agent_id=primary&q=trace")
            assert missing.status_code == 422


def test_feedback_list_returns_not_found_for_unknown_agent() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root) as client:
            response = client.get("/api/v1/feedback?agent_id=ghost&after=0")
            assert response.status_code == 404


def test_reasoning_trace_route_returns_compact_trace() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root) as client:
            request_id = _send(client, "s-1", "hello")
            terminal = _collect_terminal_response(client, "companion", request_id)
            trace_id = terminal["trace_id"]

            reasoning_trace = client.get(
                f"/api/v1/agent/primary/session/s-1/trace/{trace_id}/reasoning",
            )
            assert reasoning_trace.status_code == 200
            payload = reasoning_trace.json()["data"]
            assert payload["source"] == "runtime_event_log"
            assert payload["agent_id"] == "primary"
            assert payload["session_id"] == "s-1"
            assert payload["trace_id"] == trace_id
            assert payload["status"] == "completed"
            assert payload["steps"]
            assert payload["summary"]["total_steps"] >= 1
            assert payload["steps"][0]["title"]


def test_reasoning_trace_route_rejects_blank_scope_values() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root) as client:
            response = client.get(
                "/api/v1/agent/primary/session/%20/trace/trace-1/reasoning",
            )
            assert response.status_code == 400
            payload = response.json()["error"]
            assert payload["code"] == "INVALID_REQUEST"
            assert payload["message"] == "session_id is required"


def test_memory_search_uses_agent_memory_store_by_default() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root) as client:
            request_id = _send(client, "s-1", "hello world")
            payload = _collect_terminal_response(client, "companion", request_id)
            assert payload["response"]["text"] == "primary-ok"

            search = client.get(
                "/api/v1/telemetry/memory/search",
                params={
                    "q": "@user: hello",
                    "agent_id": "primary",
                    "session_id": "s-1",
                },
            )
            assert search.status_code == 200
            payload = search.json()["data"]
            assert payload["agent_id"] == "primary"
            assert payload["session_id"] == "s-1"
            assert payload["results"]
            assert payload["results"][0]["preview"]


def test_workflow_routes_include_default_workflows() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, evals=True) as client:
            listed = client.get("/api/v1/workflow")
            assert listed.status_code == 200
            assert [
                workflow["workflow_id"]
                for workflow in listed.json()["data"]["workflows"]
            ] == MASHER_WORKFLOW_IDS

            submitted = client.post("/api/v1/workflow/changelog/run", json={})
            assert submitted.status_code == 404
            assert submitted.json()["error"]["code"] == "WORKFLOW_NOT_FOUND"

            legacy_activity = client.get("/api/v1/telemetry/workflows")
            assert legacy_activity.status_code == 404


def test_workflow_routes_list_and_run_registered_workflows() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, workflow_enabled=True) as client:
            listed = client.get("/api/v1/workflow")
            assert listed.status_code == 200
            workflows = listed.json()["data"]["workflows"]
            changelog = next(
                item for item in workflows if item["workflow_id"] == "changelog"
            )
            assert changelog == {
                    "workflow_id": "changelog",
                    "display_name": "changelog",
                    "description": "",
                    "mode": "pipeline",
                    "step_count": 1,
                    "step_kinds": {"code": 0, "agent": 1, "sandbox": 0},
                    "step_preview": [
                        {
                            "ordinal": 0,
                            "step_id": "scan-codebase-and-append-changelog",
                            "kind": "agent",
                            "agent_id": "changelog-agent",
                        }
                    ],
                    "history_available": True,
                    "latest_run": None,
                }

            described = client.get("/api/v1/workflow/changelog")
            assert described.status_code == 200
            definition = described.json()["data"]
            assert definition["mode"] == "pipeline"
            assert "target_agent_id" in definition["input_schema"]["properties"]
            assert definition["steps"] == [
                {
                    "ordinal": 0,
                    "step_id": "scan-codebase-and-append-changelog",
                    "kind": "agent",
                    "input_schema": None,
                    "output_schema": {"type": "object"},
                    "timeout_s": None,
                    "agent_id": "changelog-agent",
                    "instruction": None,
                    "skill_name": None,
                }
            ]

            hold = _hold_runs()
            with hold:
                submitted = client.post(
                    "/api/v1/workflow/changelog/run", json={"app_id": "app-1", "policy_id": "p-1"}
                )
            assert submitted.status_code == 200
            payload = submitted.json()["data"]
            assert payload["workflow_id"] == "changelog"
            assert payload["status"] == "queued"
            runner_id = _runtime_state(client).host.runner_id
            assert payload["run_id"].startswith(f"mw:{runner_id}:changelog:")
            assert [run.run_id for run in hold.started] == [payload["run_id"]]


def test_workflow_only_pool_serves_and_completes_runs() -> None:
    """A host with one code-only workflow and no user agents is a valid deploy."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with patch.dict(
            os.environ,
            {"MASH_DATA_DIR": str(root), "MASH_DATABASE_URL": ""},
        ):
            host = (
                HostBuilder()
                .workflow(
                    WorkflowSpec(
                        workflow_id="doubler",
                        input_model=DoublerInput,
                        steps=[
                            CodeStep(
                                step_id="double",
                                run=_double_code_step,
                                input=DoublerInput,
                                output=DoublerOutput,
                            )
                        ],
                    )
                )
                .build()
            )
            app = create_app(
                host,
                config=MashHostConfig(
                    runtime_database_url="postgresql://test/runtime"
                ),
            )
            with TestClient(app) as client:
                listed_agents = client.get("/api/v1/agent")
                assert listed_agents.status_code == 200
                # Only the companion, which every host has for its hosts.
                assert [a["agent_id"] for a in listed_agents.json()["data"]["agents"]] == [
                    "workflow-manager", "companion"
                ]

                listed = client.get("/api/v1/workflow")
                assert listed.status_code == 200
                workflow_ids = [
                    workflow["workflow_id"]
                    for workflow in listed.json()["data"]["workflows"]
                ]
                assert "doubler" in workflow_ids

                submitted = client.post(
                    "/api/v1/workflow/doubler/run", json={"input": {"n": 21}}
                )
                assert submitted.status_code == 200
                run_id = submitted.json()["data"]["run_id"]

                for _ in range(100):
                    detail = client.get(f"/api/v1/workflow/doubler/runs/{run_id}")
                    assert detail.status_code == 200
                    run = detail.json()["data"]
                    if run["status"] == "completed":
                        break
                    time.sleep(0.02)
                assert run["status"] == "completed"
                assert run["result"] == {"n": 21, "doubled": 42}


def test_workflow_run_accepts_input_object() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, workflow_enabled=True) as client:
            hold = _hold_runs()
            with hold:
                submitted = client.post(
                    "/api/v1/workflow/changelog/run",
                    json={"input": {"target_agent_id": "primary"}, "app_id": "app-1", "policy_id": "p-1"},
                )
            assert submitted.status_code == 200
            [run] = hold.started
            assert run.workflow_input == {"target_agent_id": "primary"}
            assert (run.app_id, run.policy_id, run.policy) == ("app-1", "p-1", DEFAULT_POLICY)


def test_workflow_run_with_agents_requires_an_app_and_a_policy() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, workflow_enabled=True) as client:
            with patch.object(WorkflowRunner, "start") as start:
                missing = client.post("/api/v1/workflow/changelog/run", json={})
                app_only = client.post(
                    "/api/v1/workflow/changelog/run", json={"app_id": "app-1"}
                )
                invalid = client.post(
                    "/api/v1/workflow/changelog/run",
                    json={"app_id": "has space", "policy_id": "p-1"},
                )
                unknown = client.post(
                    "/api/v1/workflow/changelog/run",
                    json={"app_id": "app-1", "policy_id": "nope"},
                )
            for resp in (missing, app_only):
                assert resp.status_code == 400
                assert resp.json()["error"]["code"] == "APP_AND_POLICY_REQUIRED"
            assert invalid.status_code == 400
            assert invalid.json()["error"]["code"] == "INVALID_APP_ID"
            assert unknown.status_code == 404
            assert unknown.json()["error"]["code"] == "POLICY_NOT_FOUND"
            start.assert_not_called()


def test_workflow_run_rejects_non_object_input() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, workflow_enabled=True) as client:
            response = client.post(
                "/api/v1/workflow/changelog/run",
                json={"input": ["bad"]},
            )
            assert response.status_code == 422


def test_workflow_run_rejects_invalid_typed_input_before_enqueue() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, workflow_enabled=True) as client:
            with patch.object(WorkflowRunner, "start") as start:
                response = client.post(
                    "/api/v1/workflow/changelog/run",
                    json={"input": {"count": "not-an-integer"}, "app_id": "app-1", "policy_id": "p-1"},
                )
            assert response.status_code == 422
            assert response.json()["error"]["code"] == "WORKFLOW_INPUT_INVALID"
            assert response.json()["error"]["details"]["errors"][0]["loc"] == [
                "count"
            ]
            start.assert_not_called()


def test_workflow_run_returns_not_found_for_unknown_workflow() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, workflow_enabled=True) as client:
            response = client.post("/api/v1/workflow/missing/run", json={})
            assert response.status_code == 404
            assert response.json()["error"]["code"] == "WORKFLOW_NOT_FOUND"


def test_workflow_run_returns_conflict_for_duplicate_active_dedup_key() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, workflow_enabled=True) as client:
            with _hold_runs():
                first = client.post(
                    "/api/v1/workflow/changelog/run",
                    json={"dedup_key": "manual", "app_id": "app-1", "policy_id": "p-1"},
                )
                response = client.post(
                    "/api/v1/workflow/changelog/run",
                    json={"dedup_key": "manual", "app_id": "app-1", "policy_id": "p-1"},
                )
            assert response.status_code == 409
            payload = response.json()["error"]
            assert payload["code"] == "WORKFLOW_DUPLICATE_RUN"
            assert payload["details"]["run_id"] == first.json()["data"]["run_id"]


def test_workflow_schedule_routes_create_list_pause_resume_and_cancel() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        with _build_test_client(Path(tmp), workflow_enabled=True, digest=True) as client:
            created = client.post(
                "/api/v1/workflow/digest/schedules",
                json={"cron": "0 7 * * 1-5", "input": {"topic": "tech"}, "dedup_key": "daily"},
            )
            assert created.status_code == 200, created.text
            schedule = created.json()["data"]
            schedule_id = schedule["schedule_id"]
            assert (schedule["cron"], schedule["status"], schedule["until"]) == (
                "0 7 * * 1-5",
                "active",
                None,
            )
            assert schedule["next_fire_at"] > time.time()
            assert schedule["runs"] == []
            assert schedule["definition"]["steps"][0]["step_id"] == "summarize"

            again = client.post(
                "/api/v1/workflow/digest/schedules", json={"cron": "0 7 * * *", "dedup_key": "daily"}
            )
            assert again.status_code == 409
            assert again.json()["error"]["code"] == "WORKFLOW_DUPLICATE_SCHEDULE"
            assert again.json()["error"]["details"]["schedule_id"] == schedule_id

            listed = client.get("/api/v1/workflow-schedules", params={"workflow_id": "digest"})
            assert [s["schedule_id"] for s in listed.json()["data"]["schedules"]] == [schedule_id]

            paused = client.post(f"/api/v1/workflow-schedules/{schedule_id}/pause").json()["data"]
            assert (paused["status"], paused["next_fire_at"]) == ("paused", None)
            resumed = client.post(f"/api/v1/workflow-schedules/{schedule_id}/resume").json()["data"]
            assert resumed["status"] == "active" and resumed["next_fire_at"] is not None
            cancelled = client.post(f"/api/v1/workflow-schedules/{schedule_id}/cancel").json()["data"]
            assert (cancelled["status"], cancelled["end_reason"]) == ("ended", "cancelled")
            ended = client.post(f"/api/v1/workflow-schedules/{schedule_id}/pause")
            assert ended.status_code == 409
            assert ended.json()["error"]["code"] == "WORKFLOW_SCHEDULE_ENDED"

            detail = client.get(f"/api/v1/workflow-schedules/{schedule_id}")
            assert detail.json()["data"]["status"] == "ended"
            assert client.get("/api/v1/workflow-schedules/ms:nope").status_code == 404


def test_workflow_schedule_edit_changes_only_the_fields_it_names() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        with _build_test_client(Path(tmp), workflow_enabled=True, digest=True) as client:
            schedule = client.post(
                "/api/v1/workflow/digest/schedules",
                json={"cron": "0 7 * * 1-5", "input": {"topic": "tech"}},
            ).json()["data"]
            path = f"/api/v1/workflow-schedules/{schedule['schedule_id']}"

            edited = client.patch(path, json={"cron": "30 8 * * *", "until": time.time() + 86400})
            assert edited.status_code == 200, edited.text
            data = edited.json()["data"]
            assert data["cron"] == "30 8 * * *" and data["until"] is not None
            assert data["workflow_input"] == {"topic": "tech"}

            data = client.patch(path, json={"until": None, "input": {"topic": "art"}}).json()["data"]
            assert (data["cron"], data["until"], data["workflow_input"]) == (
                "30 8 * * *", None, {"topic": "art"}
            )

            too_often = client.patch(path, json={"cron": "*/10 * * * *"})
            assert too_often.status_code == 400
            assert too_often.json()["error"]["code"] == "WORKFLOW_SCHEDULE_INVALID"
            bad_input = client.patch(path, json={"input": {"topic": 3}})
            assert bad_input.status_code == 422
            assert client.patch(path, json={}).status_code == 400
            assert client.patch(path, json={"cron": None}).status_code == 400
            assert client.patch(path, json={"every": 600}).status_code == 422

            client.post(f"{path}/cancel")
            ended = client.patch(path, json={"cron": "0 9 * * *"})
            assert ended.status_code == 409
            assert client.patch("/api/v1/workflow-schedules/ms:nope", json={"cron": "0 9 * * *"}).status_code == 404


def test_workflow_schedule_routes_refuse_bad_crons_and_unschedulable_workflows() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        with _build_test_client(Path(tmp), workflow_enabled=True, digest=True) as client:
            too_often = client.post(
                "/api/v1/workflow/digest/schedules", json={"cron": "*/10 * * * *"}
            )
            assert too_often.status_code == 400
            assert too_often.json()["error"]["code"] == "WORKFLOW_SCHEDULE_INVALID"
            assert "needs an until" in too_often.json()["error"]["message"]

            no_done = client.post(
                "/api/v1/workflow/changelog/schedules",
                json={"cron": "0 7 * * *", "app_id": "app-1", "policy_id": "p-1"},
            )
            assert no_done.status_code == 400
            assert no_done.json()["error"]["code"] == "WORKFLOW_DEFINITION_INVALID"

            # A run takes no schedule; a schedule is its own resource.
            old_shape = client.post(
                "/api/v1/workflow/digest/run", json={"schedule": {"every": 600}}
            )
            assert old_shape.status_code == 422


def test_workflow_run_status_endpoint_reads_the_store() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, workflow_enabled=True) as client:
            host = _runtime_state(client).host
            run_id = f"mw:{host.runner_id}:changelog:abc"
            host.get_workflow_store()._runs[run_id] = WorkflowRunRecord(
                run_id=run_id,
                workflow_id="changelog",
                status="completed",
                result={"summary": "done"},
                created_at=1.0,
            )

            response = client.get(f"/api/v1/workflow/changelog/runs/{run_id}")
            assert response.status_code == 200
            payload = response.json()["data"]
            assert payload["run_id"] == run_id
            assert payload["workflow_id"] == "changelog"
            assert payload["status"] == "completed"
            assert payload["result"] == {"summary": "done"}
            assert payload["workflow_input"] == {}


def test_workflow_runs_endpoint_lists_every_workflows_runs_with_their_definition() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, workflow_enabled=True) as client:
            host = _runtime_state(client).host
            store = host.get_workflow_store()
            composed_id = f"mw:{host.runner_id}:composed-watch:abc"
            store._runs[composed_id] = WorkflowRunRecord(
                run_id=composed_id,
                workflow_id="composed-watch",
                status="running",
                definition={
                    "workflow_id": "composed-watch",
                    "steps": [
                        {
                            "kind": "sandbox",
                            "step_id": "check",
                            "code": "print('{}')",
                            "output_schema": {
                                "type": "object",
                                "properties": {"done": {"type": "boolean"}},
                            },
                        }
                    ],
                },
                schedule_id=f"ms:{host.runner_id}:composed-watch:abc",
                created_at=2.0,
            )
            registered_id = f"mw:{host.runner_id}:changelog:abc"
            store._runs[registered_id] = WorkflowRunRecord(
                run_id=registered_id, workflow_id="changelog", status="completed", created_at=1.0
            )

            payload = client.get("/api/v1/workflow-runs").json()["data"]
            assert [run["run_id"] for run in payload["runs"]] == [composed_id, registered_id]
            assert payload["runs"][0]["schedule_id"] == f"ms:{host.runner_id}:composed-watch:abc"
            running = client.get("/api/v1/workflow-runs", params={"status": "running"})
            assert [run["run_id"] for run in running.json()["data"]["runs"]] == [composed_id]
            scheduled = client.get(
                "/api/v1/workflow-runs",
                params={"schedule_id": f"ms:{host.runner_id}:composed-watch:abc"},
            )
            assert [run["run_id"] for run in scheduled.json()["data"]["runs"]] == [composed_id]
            store._runs[registered_id].origin_session_id = "s-9"
            mine = client.get("/api/v1/workflow-runs", params={"origin_session_id": "s-9"})
            assert [run["run_id"] for run in mine.json()["data"]["runs"]] == [registered_id]

            detail = client.get(f"/api/v1/workflow/composed-watch/runs/{composed_id}")
            assert detail.status_code == 200
            definition = detail.json()["data"]["definition"]
            assert definition["workflow_id"] == "composed-watch"
            assert definition["steps"][0]["kind"] == "sandbox"
            assert definition["steps"][0]["code"] == "print('{}')"
            assert detail.json()["data"]["agent_session_id"] == run_session_id(composed_id)


def test_workflow_runs_endpoint_lists_store_runs() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, workflow_enabled=True) as client:
            host = _runtime_state(client).host
            run_id = f"mw:{host.runner_id}:changelog:abc"
            host.get_workflow_store()._runs[run_id] = WorkflowRunRecord(
                run_id=run_id,
                workflow_id="changelog",
                status="completed",
                workflow_input={"count": 2},
                result={"summary": "done"},
                origin_session_id="session-1",
                created_at=1.0,
                started_at=1.0,
                finished_at=2.0,
            )

            response = client.get("/api/v1/workflow/changelog/runs")
            assert response.status_code == 200
            payload = response.json()["data"]
            assert payload["workflow_id"] == "changelog"
            assert len(payload["runs"]) == 1
            run = payload["runs"][0]
            assert run["run_id"] == run_id
            assert run["status"] == "completed"
            assert "result" not in run
            assert payload["limit"] == 50
            assert payload["offset"] == 0
            assert payload["has_more"] is False

            detail = client.get(f"/api/v1/workflow/changelog/runs/{run_id}")
            assert detail.status_code == 200
            run_detail = detail.json()["data"]
            assert run_detail["workflow_input"] == {"count": 2}
            assert run_detail["origin_session_id"] == "session-1"
            assert run_detail["result"] == {"summary": "done"}

            catalog = client.get("/api/v1/workflow").json()["data"]["workflows"]
            changelog = next(
                item for item in catalog if item["workflow_id"] == "changelog"
            )
            assert changelog["latest_run"] == {
                "run_id": run_id,
                "status": "completed",
                "created_at": 1.0,
                "started_at": 1.0,
                "finished_at": 2.0,
            }


def test_workflow_runs_endpoint_returns_empty_for_non_completed_status() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, workflow_enabled=True) as client:
            _save_workflow_turn(client, run_id="mw:h_static:changelog:abc")

            response = client.get(
                "/api/v1/workflow/changelog/runs",
                params={
                    "status": "failed",
                },
            )
            assert response.status_code == 200
            assert response.json()["data"]["runs"] == []


def test_workflow_runs_endpoint_reports_more_pages() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, workflow_enabled=True) as client:
            host = _runtime_state(client).host
            for index in range(2):
                run_id = f"mw:{host.runner_id}:changelog:{index}"
                host.get_workflow_store()._runs[run_id] = WorkflowRunRecord(
                    run_id=run_id,
                    workflow_id="changelog",
                    status="completed",
                    created_at=float(index + 1),
                )

            first_page = client.get(
                "/api/v1/workflow/changelog/runs",
                params={"limit": 1},
            ).json()["data"]
            second_page = client.get(
                "/api/v1/workflow/changelog/runs",
                params={"limit": 1, "offset": 1},
            ).json()["data"]

            assert first_page["runs"][0]["run_id"].endswith(":1")
            assert first_page["has_more"] is True
            assert second_page["runs"][0]["run_id"].endswith(":0")
            assert second_page["has_more"] is False


def test_workflow_runs_endpoint_respects_api_auth() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, api_key="secret", workflow_enabled=True) as client:
            unauthorized = client.get("/api/v1/workflow/changelog/runs")
            assert unauthorized.status_code == 401

            authorized = client.get(
                "/api/v1/workflow/changelog/runs",
                headers={"x-api-key": "secret"},
            )
            assert authorized.status_code == 200
            assert authorized.json()["data"]["runs"] == []


def test_workflow_run_events_streams_step_events_from_store() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, workflow_enabled=True) as client:
            host = _runtime_state(client).host
            run_id = f"mw:{host.runner_id}:changelog:abc"
            store = host.get_workflow_store()
            store._runs[run_id] = WorkflowRunRecord(
                run_id=run_id,
                workflow_id="changelog",
                status="completed",
                result={"ok": True},
                created_at=1.0,
                finished_at=2.0,
            )
            store._events.append(
                WorkflowStepEventRecord(
                    run_id=run_id,
                    workflow_id="changelog",
                    step_id="scan-codebase-and-append-changelog",
                    attempt=1,
                    event_type="step.started",
                    seq=1,
                    at=1.0,
                    payload={},
                )
            )

            with client.stream(
                "GET", f"/api/v1/workflow/changelog/runs/{run_id}/events"
            ) as stream:
                assert stream.status_code == 200
                assert "text/event-stream" in stream.headers["content-type"]
                events = _collect_sse_events(stream)

            names = [event["event"] for event in events]
            assert "step.started" in names
            assert names[-1] == "workflow.completed"
            assert events[-1]["data"]["run_id"] == run_id


def test_workflow_run_events_returns_not_found_for_unknown_run() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, workflow_enabled=True) as client:
            response = client.get(
                "/api/v1/workflow/changelog/runs/mw:wrong:changelog:abc/events"
            )
            assert response.status_code == 404
            assert response.json()["error"]["code"] == "WORKFLOW_NOT_FOUND"


def test_workflow_run_events_respects_api_auth() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with _build_test_client(root, api_key="secret", workflow_enabled=True) as client:
            host = _runtime_state(client).host
            run_id = f"mw:{host.runner_id}:changelog:abc"
            unauthorized = client.get(f"/api/v1/workflow/changelog/runs/{run_id}/events")
            assert unauthorized.status_code == 401

            host.get_workflow_store()._runs[run_id] = WorkflowRunRecord(
                run_id=run_id,
                workflow_id="changelog",
                status="completed",
                result={"ok": True},
                created_at=1.0,
                finished_at=2.0,
            )

            with client.stream(
                "GET",
                f"/api/v1/workflow/changelog/runs/{run_id}/events",
                headers={"Authorization": "Bearer secret"},
            ) as stream:
                assert stream.status_code == 200
                assert "text/event-stream" in stream.headers["content-type"]


def test_missing_admin_assets_degrade_gracefully() -> None:
    # The admin SPA is best-effort: a deployment that never built the bundle
    # still serves the API, it just does not expose the /admin route.
    with patch("mash.api.admin_ui.admin_assets_available", return_value=False):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.dict(
                os.environ,
                {
                    "MASH_DATA_DIR": str(root),
                    "MASH_DATABASE_URL": "",
                },
            ):
                host = HostBuilder().agent(
                    build_spec(agent_id="primary", response_text="primary-ok"),
                    metadata=metadata(),
                ).build()
                app = create_app(
                    host,
                    config=MashHostConfig(runtime_database_url="postgresql://test/runtime"),
                )
                with TestClient(app) as client:
                    assert client.get("/api/v1/health").status_code == 200
                    assert client.get("/admin").status_code == 404


def _send(
    client: TestClient,
    session_id: str,
    message: str,
    *,
    app_id: str = "app-1",
    headers: dict[str, str] | None = None,
    **body: Any,
) -> str:
    """Post a message as an event; the id of the companion request it starts as."""
    resp = client.post(
        f"/api/v1/sessions/{session_id}/events",
        json={
            "event_id": f"e-{time.monotonic_ns()}",
            "app_id": app_id,
            "policy_id": "p-1",
            "message": message,
            **body,
        },
        headers=headers,
    )
    assert resp.status_code == 202, resp.text
    return resp.json()["data"]["request_id"]


def _collect_terminal_response(
    client: TestClient,
    agent_id: str,
    request_id: str,
    *,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    with client.stream(
        "GET",
        f"/api/v1/agent/{agent_id}/request/{request_id}/events",
        headers=headers,
    ) as stream:
        assert stream.status_code == 200
        current_event = None
        for line in stream.iter_lines():
            if not line:
                continue
            text = line if isinstance(line, str) else line.decode("utf-8")
            if text.startswith("event:"):
                current_event = text.split(":", 1)[1].strip()
                continue
            if not text.startswith("data:") or current_event is None:
                continue
            if current_event == "request.completed":
                payload = json.loads(text.split(":", 1)[1].strip())
                assert isinstance(payload, dict)
                route = ((payload.get("response") or {}).get("metadata") or {}).get("routed")
                if route:
                    # The companion routed the message: the answer is the
                    # routed request's.
                    return _collect_terminal_response(
                        client, route["agent_id"], route["request_id"], headers=headers
                    )
                return payload
            if current_event == "request.error":
                raise AssertionError(f"request failed: {text}")
    raise AssertionError("stream ended without request.completed")


def _collect_sse_events(stream) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    current_event = None
    for line in stream.iter_lines():
        if not line:
            continue
        text = line if isinstance(line, str) else line.decode("utf-8")
        if text.startswith(":"):
            continue
        if text.startswith("event:"):
            current_event = text.split(":", 1)[1].strip()
            continue
        if text.startswith("data:") and current_event:
            payload = json.loads(text.split(":", 1)[1].strip())
            events.append({"event": current_event, "data": payload})
            if current_event in {"workflow.task.completed", "workflow.task.error", "workflow.error"}:
                break
    return events


