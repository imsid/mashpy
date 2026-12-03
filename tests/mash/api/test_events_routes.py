"""The events API: posting, dedup, the session queue, answers, cancel and streams."""

from __future__ import annotations

import json
import os
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

from mash.api import create_app
from mash.api.config import MashHostConfig
from mash.runtime import HostBuilder
from mash.sessions import event_request_id
from mash.testing.runtime_fixtures import (
    DeterministicAgentSpec,
    DeterministicLLMProvider,
    RoutingLLMProvider,
    ToolCallingLLMProvider,
    metadata,
    patch_companion_llm,
)
from mash.tools.ask_user import AskUserTool
from mash.tools.registry import ToolRegistry


class _FastSpec(DeterministicAgentSpec):
    """The agent every event is routed to, on the model a test gives it."""

    def __init__(
        self,
        provider: Any = None,
        *,
        ask: bool = False,
        slow_seconds: float = 0.0,
        sites: list[str] | None = None,
    ) -> None:
        super().__init__(agent_id="fast", response_text="done", delay_seconds=slow_seconds)
        if provider is not None:
            self.provider = provider
        self._ask = ask
        self._sites = list(sites or [])

    def build_tools(self) -> ToolRegistry:
        tools = super().build_tools()
        if self._ask:
            tools.register(AskUserTool())
        return tools

    def browser_sites(self) -> list[str]:
        return list(self._sites)


@contextmanager
def _client(provider: Any = None, *, ask: bool = False, slow_seconds: float = 0.0):
    """A host whose companion routes every event to ``fast``, on ``provider``."""
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        stack.enter_context(
            patch.dict(os.environ, {"MASH_DATA_DIR": str(Path(tmp)), "MASH_DATABASE_URL": ""})
        )
        stack.enter_context(patch_companion_llm(RoutingLLMProvider("fast")))
        host = (
            HostBuilder()
            .agent(_FastSpec(provider, ask=ask, slow_seconds=slow_seconds), metadata=metadata())
            .build()
        )
        app = create_app(
            host, config=MashHostConfig(runtime_database_url="postgresql://test/runtime")
        )
        with TestClient(app) as client:
            client.put("/api/v1/policies/p-2", json={})
            yield client


def _post(client: TestClient, event_id: str, session_id: str = "s-1", **body: Any):
    return client.post(
        f"/api/v1/sessions/{session_id}/events",
        json={
            "event_id": event_id,
            "app_id": "app-1",
            "policy_id": "p-1",
            "message": f"message {event_id}",
            **body,
        },
    )


def _get(client: TestClient, event_id: str, session_id: str = "s-1") -> dict[str, Any]:
    resp = client.get(f"/api/v1/sessions/{session_id}/events/{event_id}")
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _wait(client: TestClient, event_id: str, statuses: set[str], session_id: str = "s-1"):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        state = _get(client, event_id, session_id)
        if state["status"] in statuses:
            return state
        time.sleep(0.03)
    raise AssertionError(f"{event_id} never reached {statuses}: {state}")


def _frames(client: TestClient, path: str) -> list[tuple[str, dict]]:
    frames: list[tuple[str, dict]] = []
    with client.stream("GET", path) as resp:
        assert resp.status_code == 200
        name = None
        for line in resp.iter_lines():
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:") and name:
                frames.append((name, json.loads(line[5:].strip())))
                if name in ("request.completed", "request.error", "request.cancelled", "event.cancelled"):
                    break
    return frames


def _session_requests(client: TestClient, session_id: str = "s-1") -> dict[str, list[dict]]:
    """The session's requests by agent: the companion's, and the ones it routed."""
    resp = client.get(f"/api/v1/agent/companion/sessions/{session_id}/requests")
    by_agent: dict[str, list[dict]] = {}
    for record in resp.json()["data"]["requests"]:
        by_agent.setdefault(record["agent_id"], []).append(record)
    return by_agent


def test_an_event_runs_as_a_request_with_a_derived_id_and_keeps_its_outcome() -> None:
    with _client() as client:
        resp = _post(client, "e-1")
        assert resp.status_code == 202, resp.text
        data = resp.json()["data"]
        assert data["request_id"] == event_request_id("s-1", "e-1")
        assert data["seq"] >= 1

        done = _wait(client, "e-1", {"completed"})
        assert done["response"]["text"] == "done"
        assert done["request_id"] == event_request_id("s-1", "e-1")
        assert done["app_id"] == "app-1"
        assert done["closed_at"] >= done["started_at"] >= done["received_at"]
        requests = _session_requests(client)
        [record] = requests["companion"]
        assert record["request_id"] == done["request_id"]
        assert (record["app_id"], record["policy_id"]) == ("app-1", "p-1")
        # The routed request runs in the same session, under the same app and policy.
        [routed] = requests["fast"]
        assert routed["parent_request_id"] == done["request_id"]
        assert (routed["app_id"], routed["policy_id"]) == ("app-1", "p-1")


def test_a_seen_event_returns_its_row_and_runs_once() -> None:
    with _client() as client:
        first = _post(client, "e-1")
        assert first.status_code == 202
        for body in ({}, {"message": "something else"}, {"app_id": "app-9", "policy_id": "nope"}):
            again = _post(client, "e-1", **body)
            assert again.status_code == 200, again.text
            assert again.json()["data"]["seq"] == first.json()["data"]["seq"]
        _wait(client, "e-1", {"completed"})
        assert _post(client, "e-1").status_code == 200
        assert {agent: len(r) for agent, r in _session_requests(client).items()} == {
            "companion": 1,
            "fast": 1,
        }


def test_events_in_a_session_run_one_at_a_time_in_order() -> None:
    with _client(DeterministicLLMProvider(response_text="done", delay_seconds=0.3)) as client:
        for event_id in ("e-1", "e-2", "e-3"):
            assert _post(client, event_id).status_code == 202
        assert _get(client, "e-2")["status"] == "queued"
        assert _get(client, "e-3")["status"] == "queued"
        # Another session runs at once.
        assert _post(client, "x-1", session_id="s-2").status_code == 202
        _wait(client, "x-1", {"running", "completed"}, session_id="s-2")

        states = [_wait(client, e, {"completed"}) for e in ("e-1", "e-2", "e-3")]
        starts = [state["started_at"] for state in states]
        closes = [state["closed_at"] for state in states]
        # Each starts after the one before it closed.
        assert starts[1] >= closes[0] and starts[2] >= closes[1]
        ledger = client.get("/api/v1/sessions/s-1/events").json()["data"]["events"]
        assert [e["event_id"] for e in ledger] == ["e-1", "e-2", "e-3"]
        assert [e["seq"] for e in ledger] == sorted(e["seq"] for e in ledger)


def test_listings_filter_on_the_reported_status() -> None:
    with _client(DeterministicLLMProvider(response_text="done", delay_seconds=0.5)) as client:
        _post(client, "e-1")
        _post(client, "e-2")
        _post(client, "o-1", session_id="s-other")
        _wait(client, "e-1", {"running"})
        _wait(client, "o-1", {"running"}, session_id="s-other")
        running = client.get(
            "/api/v1/events", params={"status": "running,waiting"}
        ).json()["data"]["events"]
        assert [e["event_id"] for e in running] == ["e-1", "o-1"]
        queued = client.get(
            "/api/v1/sessions/s-1/events", params={"status": "queued"}
        ).json()["data"]["events"]
        assert [e["event_id"] for e in queued] == ["e-2"]
        assert client.get(
            "/api/v1/events", params={"status": "later"}
        ).status_code == 400
        _wait(client, "e-2", {"completed"})
        page = client.get(
            "/api/v1/events", params={"after_seq": 0, "limit": 1}
        ).json()["data"]["events"]
        assert [e["event_id"] for e in page] == ["e-1"]


def test_a_session_keeps_its_policy() -> None:
    with _client() as client:
        assert _post(client, "e-1").status_code == 202
        # host_id is the host's own; an event that sends one is refused.
        assert _post(client, "e-2", host_id="other").status_code == 400
        policy = _post(client, "e-3", policy_id="p-2")
        assert policy.status_code == 409
        assert policy.json()["error"]["code"] == "SESSION_POLICY_MISMATCH"
        # The app is not bound.
        assert _post(client, "e-4", app_id="app-2").status_code == 202
        assert _wait(client, "e-4", {"completed"})["app_id"] == "app-2"


def test_bad_events_are_refused_and_insert_nothing() -> None:
    with _client() as client:
        assert _post(client, "e-2", policy_id="nope").json()["error"]["code"] == "POLICY_NOT_FOUND"
        bad_schema = _post(client, "e-3", structured_output=["not", "a", "schema"])
        assert bad_schema.status_code == 400
        assert bad_schema.json()["error"]["code"] == "INVALID_STRUCTURED_OUTPUT"
        for body in (
            {"message": ""},
            {"app_id": "has space"},
            {"surprise": 1},
            {"source": "workflow"},
        ):
            assert _post(client, "e-4", **body).status_code == 400, body
        bad_id = client.post("/api/v1/sessions/s-1/events", json={"event_id": "has space"})
        assert bad_id.status_code == 400
        assert client.get("/api/v1/sessions/s-1/events").json()["data"]["events"] == []


def _companion_route(client: TestClient, request_id: str) -> tuple[dict, list[str]]:
    """The companion request's ``routed`` metadata and the types of its trace events."""
    frames = _frames(client, f"/api/v1/agent/companion/request/{request_id}/events")
    types = [data["event_type"] for name, data in frames if name == "agent.trace"]
    return frames[-1][1]["response"]["metadata"]["routed"], types


def test_an_event_that_names_an_agent_is_routed_to_it_without_classifying() -> None:
    with _client() as client:
        assert _post(client, "e-1", agent_id="fast").status_code == 202
        done = _wait(client, "e-1", {"completed"})
        assert (done["agent_id"], done["response"]["text"]) == ("fast", "done")
        routed, types = _companion_route(client, done["request_id"])
        assert (routed["agent_id"], routed["picked_by"]) == ("fast", "caller")
        assert "chat.end" not in types and "mash.context_load.end" not in types, types
        # An event that names no agent is classified, and says it named none.
        assert _post(client, "e-2").status_code == 202
        other = _wait(client, "e-2", {"completed"})
        assert other["agent_id"] is None
        routed, types = _companion_route(client, other["request_id"])
        assert routed["picked_by"] == "classifier" and "chat.end" in types, types


def test_an_event_that_names_an_unknown_agent_is_refused() -> None:
    with _client() as client:
        for agent_id in ("nobody", "companion", 7):
            resp = _post(client, "e-1", agent_id=agent_id)
            assert resp.status_code == 400, agent_id
            assert resp.json()["error"]["code"] == "UNKNOWN_AGENT"
        assert client.get("/api/v1/sessions/s-1/events").json()["data"]["events"] == []


def test_an_answer_goes_to_the_events_request_and_never_inserts() -> None:
    provider = ToolCallingLLMProvider(tool_name="AskUser", arguments={"question": "Which one?"})
    with _client(provider, ask=True) as client:
        _post(client, "e-1")
        waiting = _wait(client, "e-1", {"waiting"})
        [interaction] = waiting["interactions"]
        interaction_id = interaction["interaction_id"]
        assert interaction["prompt"] == "Which one?"

        mixed = client.post(
            "/api/v1/sessions/s-1/events",
            json={"event_id": "e-1", "interaction_id": interaction_id, "response": "x", "message": "hi"},
        )
        assert mixed.status_code == 400
        unknown = client.post(
            "/api/v1/sessions/s-1/events",
            json={"event_id": "e-1", "interaction_id": "itr_nope", "response": "x"},
        )
        assert unknown.json()["error"]["code"] == "INTERACTION_NOT_FOUND"
        missing = client.post(
            "/api/v1/sessions/s-1/events",
            json={"event_id": "e-9", "interaction_id": interaction_id, "response": "x"},
        )
        assert missing.json()["error"]["code"] == "EVENT_NOT_FOUND"

        answer = {"event_id": "e-1", "interaction_id": interaction_id, "response": "the blue one"}
        resp = client.post("/api/v1/sessions/s-1/events", json=answer)
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["interaction_id"] == interaction_id
        assert _wait(client, "e-1", {"completed"})["response"]["text"] == "the blue one"
        # The same answer again is fine; another is refused.
        assert client.post("/api/v1/sessions/s-1/events", json=answer).status_code == 200
        other = client.post("/api/v1/sessions/s-1/events", json={**answer, "response": "red"})
        assert other.status_code == 409
        assert other.json()["error"]["code"] == "INTERACTION_CLOSED"
        assert [e["event_id"] for e in client.get("/api/v1/sessions/s-1/events").json()["data"]["events"]] == ["e-1"]


def test_a_message_while_an_event_waits_queues_behind_it() -> None:
    provider = ToolCallingLLMProvider(tool_name="AskUser", arguments={"question": "Which one?"})
    with _client(provider, ask=True) as client:
        _post(client, "e-1")
        waiting = _wait(client, "e-1", {"waiting"})
        assert _post(client, "e-2").status_code == 202
        assert _get(client, "e-2")["status"] == "queued"
        interaction_id = waiting["interactions"][0]["interaction_id"]
        client.post(
            "/api/v1/sessions/s-1/events",
            json={"event_id": "e-1", "interaction_id": interaction_id, "response": "blue"},
        )
        _wait(client, "e-1", {"completed"})
        _wait(client, "e-2", {"waiting", "running", "completed"})


def test_cancel_a_queued_event_a_started_one_and_a_finished_one() -> None:
    provider = ToolCallingLLMProvider(tool_name="AskUser", arguments={"question": "Which one?"})
    with _client(provider, ask=True) as client:
        _post(client, "e-1")
        _wait(client, "e-1", {"waiting"})
        _post(client, "e-2")
        cancelled = client.post("/api/v1/sessions/s-1/events/e-2/cancel")
        assert cancelled.status_code == 200
        assert cancelled.json()["data"]["status"] == "cancelled"
        assert cancelled.json()["data"]["request_id"] is None
        assert _frames(client, "/api/v1/sessions/s-1/events/e-2/stream")[-1][0] == "event.cancelled"

        assert client.post("/api/v1/sessions/s-1/events/e-1/cancel").status_code == 200
        _wait(client, "e-1", {"cancelled"})
        again = client.post("/api/v1/sessions/s-1/events/e-1/cancel")
        assert again.status_code == 409
        assert again.json()["error"]["code"] == "EVENT_TERMINAL"
        assert client.post("/api/v1/sessions/s-1/events/nope/cancel").status_code == 404


def test_a_stream_opened_on_a_queued_event_relays_its_request_from_the_start() -> None:
    with _client(DeterministicLLMProvider(response_text="done", delay_seconds=0.4)) as client:
        _post(client, "e-1")
        _post(client, "e-2")
        frames = _frames(client, "/api/v1/sessions/s-1/events/e-2/stream")
        names = [name for name, _ in frames]
        assert names[0] == "event.queued"
        assert names[1] == "request.accepted"
        assert names[-1] == "request.completed"
        assert frames[-1][1]["response"]["text"] == "done"


def test_a_reconnected_stream_misses_no_frame_and_repeats_none() -> None:
    with _client() as client:
        _post(client, "e-1")
        _wait(client, "e-1", {"completed"})
        seqs: list[int] = []
        with client.stream("GET", "/api/v1/sessions/s-1/events/e-1/stream") as resp:
            for line in resp.iter_lines():
                if line.startswith("id:"):
                    seqs.append(int(line[3:].strip()))
        cut = seqs[len(seqs) // 2]
        rest: list[int] = []
        with client.stream(
            "GET", "/api/v1/sessions/s-1/events/e-1/stream", params={"after": cut}
        ) as resp:
            for line in resp.iter_lines():
                if line.startswith("id:"):
                    rest.append(int(line[3:].strip()))
        assert rest == [seq for seq in seqs if seq > cut]


def test_cancelling_an_event_cancels_its_routed_request() -> None:
    with _client(slow_seconds=5.0) as client:
        _post(client, "e-1")
        request_id = event_request_id("s-1", "e-1")
        deadline = time.monotonic() + 10
        children: list[dict] = []
        while time.monotonic() < deadline and not children:
            store = client.app.state.runtime_state.host.get_runtime_store()
            children = client.portal.call(store.list_child_requests, request_id)
            time.sleep(0.03)
        [child] = children
        assert child["status"] == "running"

        assert client.post("/api/v1/sessions/s-1/events/e-1/cancel").status_code == 200
        assert _wait(client, "e-1", {"cancelled"})["status"] == "cancelled"
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            [child] = client.portal.call(store.list_child_requests, request_id)
            if child["status"] != "running":
                break
            time.sleep(0.03)
        assert child["status"] == "cancelled"


def test_a_browser_handoff_mints_a_link_each_time_someone_asks() -> None:
    from urllib.parse import urlsplit

    from mash.browser.manager import BrowserManager
    from mash.testing.browsers import FakePage, LocalBrowserProvider

    provider = ToolCallingLLMProvider(tool_name="browser_handoff", arguments={"reason": "Sign in"})
    browsers = LocalBrowserProvider(pages={"https://www.pge.com/": FakePage(title="PG&E")})
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        stack.enter_context(
            patch.dict(os.environ, {"MASH_DATA_DIR": str(Path(tmp)), "MASH_DATABASE_URL": ""})
        )
        stack.enter_context(patch_companion_llm(RoutingLLMProvider("fast")))
        host = (
            HostBuilder()
            .agent(_FastSpec(provider, sites=["https://*.pge.com"]), metadata=metadata())
            .build()
        )
        host.configure_browsers(BrowserManager(browsers, host_secret="local-agents"))
        app = create_app(
            host,
            config=MashHostConfig(
                runtime_database_url="postgresql://test/runtime",
                host_secret="local-agents",
                public_url="http://testserver",
            ),
        )
        with TestClient(app) as client:
            _post(client, "e-1")
            waiting = _wait(client, "e-1", {"waiting"})
            [interaction] = waiting["interactions"]
            assert interaction["type"] == "browser"
            assert "url" not in interaction
            handoff = f"/api/v1/sessions/s-1/events/e-1/interactions/{interaction['interaction_id']}/handoff"

            first = client.post(handoff)
            assert first.status_code == 200, first.text
            second = client.post(handoff).json()["data"]
            link = first.json()["data"]["url"]
            assert link != second["url"] and isinstance(second["expires_at"], int)
            path = urlsplit(link).path
            assert client.get(path, follow_redirects=False).status_code == 307

            assert client.post(
                "/api/v1/sessions/s-1/events/e-1/interactions/itr_nope/handoff"
            ).json()["error"]["code"] == "INTERACTION_NOT_FOUND"
            client.post(
                "/api/v1/sessions/s-1/events",
                json={"event_id": "e-1", "interaction_id": interaction["interaction_id"], "response": "done"},
            )
            _wait(client, "e-1", {"completed"})
            # The interaction closed: its links stop working, and no new one is made.
            assert client.get(path, follow_redirects=False).status_code == 404
            assert client.post(handoff).json()["error"]["code"] == "INTERACTION_NOT_FOUND"
    import asyncio

    asyncio.run(browsers.close())


def test_the_handoff_route_needs_browsers_and_a_browser_interaction() -> None:
    provider = ToolCallingLLMProvider(tool_name="AskUser", arguments={"question": "Which?"})
    with _client(provider, ask=True) as client:
        _post(client, "e-1")
        [interaction] = _wait(client, "e-1", {"waiting"})["interactions"]
        resp = client.post(
            f"/api/v1/sessions/s-1/events/e-1/interactions/{interaction['interaction_id']}/handoff"
        )
        assert resp.status_code == 503
        assert resp.json()["error"]["code"] == "BROWSER_UNAVAILABLE"


def test_the_event_stream_runs_on_into_the_routed_request() -> None:
    with _client() as client:
        _post(client, "e-1")
        _wait(client, "e-1", {"completed"})
        frames: list[tuple[str, int, dict]] = []
        with client.stream("GET", "/api/v1/sessions/s-1/events/e-1/stream") as resp:
            name, seq = None, None
            for line in resp.iter_lines():
                if line.startswith("id:"):
                    seq = int(line[3:].strip())
                elif line.startswith("event:"):
                    name = line[6:].strip()
                elif line.startswith("data:") and name:
                    frames.append((name, seq, json.loads(line[5:].strip())))
        names = [name for name, _, _ in frames]
        # One end frame: the routed request's. The companion's is left out.
        assert names.count("request.completed") == 1
        assert names[-1] == "request.completed"
        assert frames[-1][2]["response"]["text"] == "done"
        assert frames[-1][2]["agent_id"] == "fast"
        accepted = [data for name, _, data in frames if name == "request.accepted"]
        assert [a["agent_id"] for a in accepted] == ["companion", "fast"]
        seqs = [seq for _, seq, _ in frames if seq is not None]
        assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
