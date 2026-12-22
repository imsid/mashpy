"""EventService over a fake host: restart recovery, resubmission and refusals."""

from __future__ import annotations

import asyncio
import unittest
from typing import Any

from mash.policies import PolicyStore
from mash.runtime.client import AgentRequestRefusedError
from mash.sessions import EventService, EventStore, NewEvent, event_request_id

URL = "postgresql://test/runtime"


class _Requests:
    """The companion's requests: which exist, and their streams' end frames."""

    def __init__(self) -> None:
        self.existing: set[str] = set()
        self.submitted: list[str] = []
        self.refuse: set[str] = set()
        self.cancelled: list[str] = []
        # (session id, reason) per compaction the watcher asked for, and
        # whether the event was still open when it asked.
        self.compactions: list[tuple[str, str, bool]] = []
        self.compact_error: Exception | None = None
        self.store: Any = None
        self.sources: dict[str, Any] = {}

    async def has_request(self, request_id: str) -> bool:
        return request_id in self.existing

    async def list_request_events(self, request_id: str) -> list:
        return []


class _Companion:
    def __init__(self, requests: _Requests) -> None:
        self._requests = requests

    async def stream_response(self, request_id: str, *, after: int = 0):
        yield {"event": "request.accepted", "data": {"request_id": request_id}, "seq": 1}
        await asyncio.sleep(0)
        yield {"event": "request.completed", "data": {"response": {"text": request_id}}, "seq": 2}

    async def cancel_request(self, request_id: str) -> dict:
        self._requests.cancelled.append(request_id)
        return {}

    async def compact_session(self, session_id: str, *, reason: str = "manual") -> dict:
        events = await self._requests.store.list_events(session_id=session_id)
        still_open = any(e.status == "started" for e in events)
        self._requests.compactions.append((session_id, reason, still_open))
        if self._requests.compact_error is not None:
            raise self._requests.compact_error
        return {"summary_text": "", "trace_id": ""}


class _Host:
    host_id = "assistant"

    def __init__(self, requests: _Requests) -> None:
        self.requests = requests

    def get_runtime_store(self) -> _Requests:
        return self.requests

    def get_client(self, agent_id: str) -> _Companion:
        return _Companion(self.requests)

    async def cancel_with_children(self, agent_id: str, request_id: str) -> dict:
        self.requests.cancelled.append(request_id)
        return {}

    async def submit_request(self, *, request_id: str, **kwargs: Any) -> dict:
        self.requests.sources[request_id] = kwargs.get("source")
        if request_id in self.requests.refuse:
            raise AgentRequestRefusedError("POST request refused (status=400): bad")
        self.requests.submitted.append(request_id)
        self.requests.existing.add(request_id)
        return {"request_id": request_id}


def _new(event_id: str) -> NewEvent:
    return NewEvent(
        event_id=event_id, app_id="app-1", policy_id="p-1", message=event_id
    )


class EventServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.requests = _Requests()
        self.store = EventStore(URL, PolicyStore(URL))
        self.requests.store = self.store

    async def _until(self, check, timeout: float = 5.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while not await check():
            if asyncio.get_running_loop().time() > deadline:
                self.fail("condition never held")
            await asyncio.sleep(0.01)

    async def _statuses(self) -> list[str]:
        return [e.status for e in await self.store.list_events(session_id="s-1")]

    async def test_a_restarted_host_follows_started_events_and_drains_the_queue(self) -> None:
        # Before the restart: e-1 started and its request exists; e-2 started
        # but its request never landed; e-3 queued.
        for event_id in ("e-1", "e-2", "e-3"):
            await self.store.insert_event(
                "s-1", event_id, host_id="assistant", policy_id="p-1", body=_new(event_id).body()
            )
        await self.store.claim_next("s-1")
        self.requests.existing.add(event_request_id("s-1", "e-1"))

        service = EventService(_Host(self.requests), self.store)
        await service.start()
        await self._until(lambda: self._done(3))
        await service.close()

        rows = await self.store.list_events(session_id="s-1")
        self.assertEqual([r.status for r in rows], ["completed"] * 3)
        self.assertEqual([r.response["text"] for r in rows], [r.request_id for r in rows])
        # e-1's request existed: only e-2 and e-3 were submitted, once each.
        self.assertEqual(
            self.requests.submitted,
            [event_request_id("s-1", "e-2"), event_request_id("s-1", "e-3")],
        )
        starts = [r.started_at for r in rows]
        self.assertEqual(starts, sorted(starts))

    async def _done(self, count: int) -> bool:
        return (await self._statuses()).count("completed") == count

    async def test_a_refused_submit_fails_the_event_and_the_next_one_starts(self) -> None:
        self.requests.refuse.add(event_request_id("s-1", "e-1"))
        service = EventService(_Host(self.requests), self.store)
        await service.start()
        await service.post_event("s-1", _new("e-1"))
        await service.post_event("s-1", _new("e-2"))
        await self._until(lambda: self._closed(2))
        await service.close()
        first, second = await self.store.list_events(session_id="s-1")
        self.assertEqual((first.status, first.error["error_type"]), ("failed", "refused"))
        self.assertEqual(second.status, "completed")
        # The event reports the message it posted, so a client can replay it.
        described = await service.describe(second)
        self.assertEqual(described["message"], second.body["message"])
        self.assertTrue(described["message"])

    async def test_an_event_reports_the_metadata_it_was_posted_with(self) -> None:
        service = EventService(_Host(self.requests), self.store)
        await service.start()
        new = NewEvent(
            event_id="e-1",
            app_id="app-1",
            policy_id="p-1",
            message="Book a demo",
            metadata={"command": "demo"},
        )
        await service.post_event("s-1", new)
        await service.post_event("s-1", _new("e-2"))
        await self._until(lambda: self._done(2))
        # Listed as a client reads them to replay the session and retry.
        listed = await service.list_events(session_id="s-1")
        await service.close()
        self.assertEqual([e["metadata"] for e in listed], [{"command": "demo"}, None])

    async def _closed(self, count: int) -> bool:
        return sum(s in ("completed", "failed", "cancelled") for s in await self._statuses()) == count

    async def test_a_new_session_records_the_hosts_id(self) -> None:
        service = EventService(_Host(self.requests), self.store)
        await service.start()
        await service.post_event("s-1", _new("e-1"))
        await self._until(lambda: self._done(1))
        await service.close()
        self.assertEqual((await self.store.get_session("s-1")).host_id, "assistant")

    async def test_the_board_is_summarized_after_each_turn_before_the_event_closes(self) -> None:
        service = EventService(_Host(self.requests), self.store)
        await service.start()
        await service.post_event("s-1", _new("e-1"))
        await service.post_event("s-1", _new("e-2"))
        await self._until(lambda: self._done(2))
        await service.close()
        self.assertEqual(self.requests.compactions, [("s-1", "auto", True)] * 2)

    async def test_a_failed_summary_still_closes_the_event(self) -> None:
        self.requests.compact_error = RuntimeError("model down")
        service = EventService(_Host(self.requests), self.store)
        await service.start()
        await service.post_event("s-1", _new("e-1"))
        await self._until(lambda: self._done(1))
        await service.close()
        self.assertEqual(len(self.requests.compactions), 1)


class EventSourceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.requests = _Requests()
        self.store = EventStore(URL, PolicyStore(URL))
        self.requests.store = self.store

    async def test_a_workflow_event_runs_with_its_source(self) -> None:
        service = EventService(_Host(self.requests), self.store)
        await service.start()
        new = NewEvent(
            event_id="run:r-1:exit",
            app_id="app-1",
            policy_id="p-1",
            message="exited",
            source="workflow",
        )
        record, _ = await service.post_event("s-1", new)
        await service.post_event("s-1", _new("e-2"))
        for _ in range(500):
            if len(self.requests.sources) == 2:
                break
            await asyncio.sleep(0.01)
        await service.close()

        self.assertEqual((await service.describe(record))["source"], "workflow")
        self.assertEqual(
            self.requests.sources,
            {
                event_request_id("s-1", "run:r-1:exit"): "workflow",
                event_request_id("s-1", "e-2"): "user",
            },
        )

    async def test_follow_new_yields_every_sessions_new_events(self) -> None:
        service = EventService(_Host(self.requests), self.store)
        await service.start()
        await service.post_event("s-1", _new("e-1"))
        followed = service.follow_new(keepalive_seconds=5)
        first = await anext(followed)
        pending = asyncio.ensure_future(anext(followed))
        await asyncio.sleep(0.05)
        await service.post_event("s-2", _new("e-2"))
        second = await asyncio.wait_for(pending, 2)
        await followed.aclose()
        await service.close()

        self.assertEqual((first["session_id"], first["event_id"]), ("s-1", "e-1"))
        self.assertEqual((second["session_id"], second["event_id"]), ("s-2", "e-2"))

    async def test_follow_new_of_one_session_skips_the_others(self) -> None:
        service = EventService(_Host(self.requests), self.store)
        await service.start()
        await service.post_event("s-1", _new("e-1"))
        await service.post_event("s-2", _new("e-2"))
        followed = service.follow_new(session_id="s-2", keepalive_seconds=5)
        first = await anext(followed)
        pending = asyncio.ensure_future(anext(followed))
        await asyncio.sleep(0.05)
        await service.post_event("s-1", _new("e-3"))
        await service.post_event("s-2", _new("e-4"))
        second = await asyncio.wait_for(pending, 2)
        await followed.aclose()
        await service.close()

        self.assertEqual((first["session_id"], first["event_id"]), ("s-2", "e-2"))
        self.assertEqual((second["session_id"], second["event_id"]), ("s-2", "e-4"))
