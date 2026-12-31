"""The companion's loop: agents take turns on one message until there is a reply.

Every test posts real events to a host. The companion's decisions are scripted.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, patch

from mash.agents.companion import (
    COMPANION_AGENT_ID,
    Answer,
    CompanionSpec,
    DecideContext,
    LoopStep,
    Route,
)
from mash.agents.cortex.workflows import _message_once
from mash.core.llm.decisions import DecisionProvider, YesNoAnswer
from mash.core.llm.types import LLMRequest, LLMResponse, LLMTokenUsage
from mash.memory.board import render_board
from mash.policies import Policy
from mash.runtime import HostBuilder
from mash.runtime.engine.route import decision_request_id, routed_request_id
from mash.sessions.loop import finish_loop, read_loop
from mash.sessions.models import event_request_id
from mash.sessions.service import EventService, NewEvent
from mash.testing.runtime_fixtures import (
    DeterministicAgentSpec,
    RoutingLLMProvider,
    ScriptedDecisionProvider,
    patch_companion_llm,
    route_answer,
)

MESSAGE = "check my email and update my journal"
Plan = Callable[[DecideContext], Route | Answer]


class _Companion(CompanionSpec):
    def __init__(self, plan: Plan, *, runs: int = 8) -> None:
        self.plan = plan
        self.runs = runs
        self.contexts: list[DecideContext] = []

    def max_agent_runs(self) -> int:
        return self.runs

    async def decide(self, ctx: DecideContext) -> Route | Answer:
        self.contexts.append(ctx)
        return self.plan(ctx)


def _inbox_then_journal(ctx: DecideContext) -> Route | Answer:
    if ctx.message != MESSAGE:
        return Route("inbox")
    if not ctx.steps:
        return Route("inbox", task="Find the emails that matter", final=False)
    return Route("journal", task=f"Add the emails in entry {ctx.steps[-1].entry}")


class _DecidingCompanion(CompanionSpec):
    """Routes with a decision model, and always wants the result back."""

    def __init__(self, decider: DecisionProvider) -> None:
        self.decider = decider

    def build_decider(self) -> DecisionProvider:
        return self.decider

    async def decide(self, ctx: DecideContext) -> Route | Answer:
        decision = await super().decide(ctx)
        return Route(decision.agent_id, final=False) if isinstance(decision, Route) else decision


class LoopTestCase(unittest.IsolatedAsyncioTestCase):
    async def _host(self, companion: CompanionSpec) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.router = RoutingLLMProvider("inbox")
        for target in (
            patch.dict(os.environ, {"MASH_DATA_DIR": tmp.name, "MASH_DATABASE_URL": ""}),
            patch_companion_llm(self.router),
        ):
            target.start()
            self.addCleanup(target.stop)
        self.seen: dict[str, list[str]] = {"inbox": [], "journal": []}
        self.gates: dict[str, tuple[asyncio.Event, asyncio.Event]] = {}
        self.fail_next: set[str] = set()
        builder = HostBuilder().companion(companion)
        for agent_id, reply in (("inbox", "Three emails."), ("journal", "Journal updated.")):
            spec = DeterministicAgentSpec(agent_id=agent_id, response_text=reply)
            self._watch_calls(agent_id, spec.provider)
            builder = builder.agent(spec)
        self.host = builder.build()
        self.host.configure_runtime_database_url("postgresql://test/runtime")
        await self.host.start()
        self.addAsyncCleanup(self.host.close)
        await self.host.get_policy_store().put("p-1", Policy())
        self.events = self.host.get_event_service()
        self.requests = self.host.get_runtime_store()
        self.memory = self.host._agent_provider.agent_servers["inbox"].runtime.store

    def _watch_calls(self, agent_id: str, provider: Any) -> None:
        """Record each call's last message; hold it at a gate, or fail it, when asked."""
        send = provider.send

        async def watched(request: LLMRequest) -> LLMResponse:
            self.seen[agent_id].append(request.messages[-1].content[0].data["text"])
            gate = self.gates.pop(agent_id, None)
            if gate is not None:
                gate[0].set()
                await gate[1].wait()
            if agent_id in self.fail_next:
                self.fail_next.discard(agent_id)
                raise RuntimeError("Error code: 400 - bad request")
            return await send(request)

        provider.send = watched

    def _gate(self, agent_id: str) -> tuple[asyncio.Event, asyncio.Event]:
        self.gates[agent_id] = gate = (asyncio.Event(), asyncio.Event())
        return gate

    async def _post(self, event_id: str, message: str = MESSAGE, **kw: Any) -> str:
        await self.events.post_event(
            "s-1",
            NewEvent(event_id=event_id, app_id="app-1", policy_id="p-1", message=message, **kw),
        )
        return event_request_id("s-1", event_id)

    async def _closed(self, event_id: str) -> Any:
        for _ in range(800):
            record = await self.events.store.get_event("s-1", event_id)
            if record.status in ("completed", "failed", "cancelled"):
                return record
            await asyncio.sleep(0.01)
        self.fail(f"event {event_id} never closed")

    async def _wait(self, event: asyncio.Event) -> None:
        await asyncio.wait_for(event.wait(), 5)

    async def _stream(self, event_id: str, after: int = 0) -> list[tuple[str, Any, Any]]:
        async def read() -> list[tuple[str, Any, Any]]:
            return [f async for f in self.events.stream("s-1", event_id, after=after) if f[0]]

        return await asyncio.wait_for(read(), 10)


class CompanionLoopTests(LoopTestCase):
    async def test_two_agents_take_turns_and_the_last_reply_is_the_events(self) -> None:
        companion = _Companion(_inbox_then_journal)
        await self._host(companion)

        root = await self._post("e-1")
        record = await self._closed("e-1")

        self.assertEqual((record.status, record.request_id), ("completed", root))
        self.assertEqual(record.response["text"], "Journal updated.")
        # What each model read.
        steps = (
            "Steps so far:\n"
            "1. inbox (entry 1), task: Find the emails that matter\n"
            "Result: Three emails."
        )
        self.assertEqual(
            [c.board[-1].content for c in companion.contexts],
            [MESSAGE, f"{MESSAGE}\n\n{steps}\n\nDecide the next step."],
        )
        self.assertEqual(
            companion.contexts[1].steps,
            (LoopStep("inbox", 1, "Three emails.", "Find the emails that matter"),),
        )
        self.assertEqual(self.seen["inbox"], [f"{MESSAGE}\n\nYour part: Find the emails that matter"])
        self.assertEqual(
            self.seen["journal"], [f"{MESSAGE}\n\n{steps}\n\nYour part: Add the emails in entry 1"]
        )
        # Every id comes from the first request's, and every entry carries it.
        second = decision_request_id(root, 2)
        self.assertEqual(
            [(r.agent_id, r.request_id) for r in await read_loop(self.requests, root)],
            [
                (COMPANION_AGENT_ID, root),
                ("inbox", routed_request_id(root)),
                (COMPANION_AGENT_ID, second),
                ("journal", routed_request_id(second)),
            ],
        )
        entries = await self.memory.read_entries("s-1")
        self.assertEqual(
            [
                (e["agent_id"], e["metadata"]["root_request_id"], e["metadata"]["step"])
                for e in entries
            ],
            [("inbox", root, 1), ("journal", root, 2)],
        )
        self.assertEqual({e["user_message"] for e in entries}, {MESSAGE})

    async def test_the_stream_is_one_numbered_run_a_reader_can_resume_anywhere(self) -> None:
        await self._host(_Companion(_inbox_then_journal))
        started, release = self._gate("journal")
        await self._post("e-1")
        # One reader follows live, through each start; the others read it back.
        live = asyncio.create_task(self._stream("e-1"))
        await self._wait(started)
        release.set()
        frames = await live
        await self._closed("e-1")

        ends = [f[0] for f in frames if f[0].split(".")[-1] in ("completed", "error", "cancelled")]
        self.assertEqual(ends, ["agent.completed", "request.completed"])
        step = next(f[1] for f in frames if f[0] == "agent.completed")
        self.assertEqual((step["agent_id"], step["response"]["text"]), ("inbox", "Three emails."))
        self.assertEqual(frames[-1][1]["response"]["text"], "Journal updated.")
        seqs = [f[2] for f in frames]
        self.assertEqual(seqs, sorted(set(seqs)))
        for position in range(len(frames)):
            rest = await self._stream("e-1", after=seqs[position]) if position + 1 < len(frames) else []
            self.assertEqual([f[2] for f in rest], seqs[position + 1 :])

    async def test_the_companion_can_reply_once_it_sees_a_result(self) -> None:
        def plan(ctx: DecideContext) -> Route | Answer:
            if len(ctx.steps) < 2:  # the same agent twice
                return Route("inbox", task=f"look {len(ctx.steps)}", final=False)
            return Answer("No new email, so I left your journal alone.")

        await self._host(_Companion(plan))
        root = await self._post("e-1")
        record = await self._closed("e-1")

        self.assertEqual(record.response["text"], "No new email, so I left your journal alone.")
        entries = await self.memory.read_entries("s-1")
        self.assertEqual([e["agent_id"] for e in entries], ["inbox", "inbox", COMPANION_AGENT_ID])
        self.assertEqual({e["metadata"]["root_request_id"] for e in entries}, {root})
        self.assertEqual(self.seen["journal"], [])

    async def test_a_failed_step_goes_back_to_the_companion(self) -> None:
        def plan(ctx: DecideContext) -> Route | Answer:
            if not ctx.steps:
                return Route("inbox", task="Read it", final=False)
            return Answer(f"The inbox failed: {ctx.steps[0].failed}")

        companion = _Companion(plan)
        await self._host(companion)
        self.fail_next.add("inbox")
        await self._post("e-1")
        frames = await self._stream("e-1")
        record = await self._closed("e-1")

        self.assertEqual(
            (record.status, record.response["text"]), ("completed", "The inbox failed: True")
        )
        self.assertIn("agent.error", [f[0] for f in frames])
        self.assertIn("Failed: Error code: 400", companion.contexts[1].board[-1].content)

    async def test_a_failed_final_step_fails_the_event(self) -> None:
        await self._host(_Companion(_inbox_then_journal))
        self.fail_next.add("journal")
        await self._post("e-1")

        self.assertEqual((await self._closed("e-1")).status, "failed")

    async def test_a_message_posted_mid_loop_waits_and_reads_it_as_finished(self) -> None:
        companion = _Companion(_inbox_then_journal)
        await self._host(companion)
        started, release = self._gate("journal")
        await self._post("e-1")
        await self._wait(started)

        await self._post("e-2", "did Dana reply?")
        self.assertEqual((await self.events.store.get_event("s-1", "e-2")).status, "queued")
        release.set()
        await self._closed("e-2")

        context = companion.contexts[-1]
        self.assertEqual((context.message, context.steps), ("did Dana reply?", ()))
        self.assertEqual(
            [m.content for m in context.board],
            [
                f"[entry 1 · inbox]\n{MESSAGE}\n(inbox's part: Find the emails that matter)",
                "Three emails.",
                "[entry 2 · journal · same request, next step]\n"
                "(journal's part: Add the emails in entry 1)",
                "Journal updated.",
                "did Dana reply?",
            ],
        )

    async def test_a_restarted_host_goes_on_with_the_loop(self) -> None:
        companion = _Companion(_inbox_then_journal)
        await self._host(companion)
        started, release = self._gate("inbox")
        root = await self._post("e-1")
        await self._wait(started)
        # The host stops watching while inbox works, and inbox ends meanwhile.
        await self.events.close()
        release.set()
        for _ in range(500):
            if not (await read_loop(self.requests, root))[-1].started:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(len(companion.contexts), 1)

        self.events = EventService(self.host, self.events.store)
        await self.events.start()
        self.addAsyncCleanup(self.events.close)
        record = await self._closed("e-1")

        self.assertEqual(record.response["text"], "Journal updated.")
        self.assertEqual((len(self.seen["inbox"]), len(self.seen["journal"])), (1, 1))

    async def test_a_cancel_reaches_a_later_agent(self) -> None:
        await self._host(_Companion(_inbox_then_journal))
        started, release = self._gate("journal")
        root = await self._post("e-1")
        await self._wait(started)

        await self.events.cancel("s-1", "e-1")
        self.assertEqual((await self._closed("e-1")).status, "cancelled")
        release.set()

        running = await self.requests.list_child_requests(root, status="running")
        self.assertEqual(running, [])
        kinds = [e["metadata"].get("type") for e in await self.memory.read_entries("s-1")]
        self.assertEqual(kinds, [None, "cancelled_request"])

    async def test_a_cancel_between_two_requests_starts_no_other(self) -> None:
        companion = _Companion(_inbox_then_journal)
        await self._host(companion)
        start = self.events._start_decision

        async def cancelled_first(record: Any, decision: Any) -> None:
            await self.events.cancel("s-1", "e-1")
            await start(record, decision)

        self.events._start_decision = cancelled_first
        await self._post("e-1")
        frames = await self._stream("e-1")

        self.assertEqual((await self._closed("e-1")).status, "cancelled")
        self.assertEqual(frames[-1][0], "request.cancelled")
        self.assertEqual(len(companion.contexts), 1)
        self.assertEqual(self.events._cancelling, set())

    async def test_after_the_last_allowed_agent_the_companion_must_reply(self) -> None:
        def plan(ctx: DecideContext) -> Route | Answer:
            if ctx.routes == [COMPANION_AGENT_ID]:
                return Answer("Here is what I have.")
            return Route("inbox", final=False)

        companion = _Companion(plan, runs=3)
        await self._host(companion)
        await self._post("e-1")

        self.assertEqual((await self._closed("e-1")).response["text"], "Here is what I have.")
        self.assertEqual(len(self.seen["inbox"]), 3)
        self.assertIn("Reply to the user now", companion.contexts[-1].board[-1].content)

    async def test_one_agent_gets_the_message_unchanged(self) -> None:
        await self._host(_Companion(lambda ctx: Route("inbox", task="made up")))
        await self._post("e-1")
        await self._closed("e-1")

        self.assertEqual(self.seen["inbox"], [MESSAGE])

    async def test_a_structured_output_goes_to_one_agent(self) -> None:
        companion = _Companion(_inbox_then_journal)
        await self._host(companion)
        schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
        root = await self._post("e-1", structured_output=schema)
        await self._closed("e-1")

        self.assertEqual(len(await read_loop(self.requests, root)), 2)
        self.assertEqual(self.seen["inbox"][0], MESSAGE)

    async def test_the_default_companion_loops_when_its_model_says_so(self) -> None:
        await self._host(CompanionSpec())
        outputs = [
            {"route": "inbox", "task": "Find the emails", "final": False, "answer": ""},
            {"route": "journal", "task": "Add them", "final": True, "answer": ""},
        ]
        self.router.send = AsyncMock(
            side_effect=[
                LLMResponse(
                    text=json.dumps(output),
                    tool_calls=[],
                    content_blocks=[],
                    thought_summary="",
                    stop_reason="end_turn",
                    usage=LLMTokenUsage(input_tokens=1, output_tokens=1, total_tokens=2),
                )
                for output in outputs
            ]
        )
        await self._post("e-1")
        record = await self._closed("e-1")

        self.assertEqual(record.response["text"], "Journal updated.")
        self.assertEqual(self.seen["inbox"], [f"{MESSAGE}\n\nYour part: Find the emails"])
        self.assertTrue(self.seen["journal"][0].endswith("Your part: Add them"))

    async def test_the_default_companion_loops_on_its_decision_models_answer(self) -> None:
        class _Decider(_DecidingCompanion):
            decide = CompanionSpec.decide

        decider = ScriptedDecisionProvider({})
        script = iter([("inbox", 0.1), ("journal", 0.8)])
        decide = decider.decide

        async def answer(request: Any) -> Any:
            self.assertEqual(list(request.questions), ["route", "final"])
            self.assertIn("- journal: ", request.questions["final"].instructions)
            route, final = next(script)
            decider._answers = {**route_answer(route), "final": YesNoAnswer(final, 0.9)}
            return await decide(request)

        decider.decide = answer
        await self._host(_Decider(decider))
        await self._post("e-1")
        await self._closed("e-1")

        self.assertEqual((len(self.seen["inbox"]), len(self.seen["journal"])), (1, 1))

    async def test_a_decision_model_ends_with_the_last_agents_reply(self) -> None:
        decider = ScriptedDecisionProvider(route_answer("inbox", 0.9))
        answers = iter(["inbox", "journal", "companion"])
        decide = decider.decide

        async def next_route(request: Any) -> Any:
            decider._answers = route_answer(next(answers), 0.9)
            return await decide(request)

        decider.decide = next_route
        await self._host(_DecidingCompanion(decider))
        await self._post("e-1")
        record = await self._closed("e-1")

        self.assertEqual(record.response["text"], "Journal updated.")
        self.assertIn("2. journal (entry 2)", decider.requests[-1].input[-1].content)

    async def test_a_loop_with_no_event_can_be_driven_to_its_end(self) -> None:
        await self._host(_Companion(_inbox_then_journal))
        accepted = await self.host.submit_request(
            message=MESSAGE, session_id="s-eval", app_id="app-1", policy_id="p-1"
        )

        last = await asyncio.wait_for(finish_loop(self.host, accepted["request_id"]), 10)

        self.assertEqual((last.agent_id, last.step), ("journal", 2))

    async def test_cortex_and_summaries_read_the_users_message_once(self) -> None:
        await self._host(_Companion(_inbox_then_journal))
        await self._post("e-1")
        await self._closed("e-1")

        turns = _message_once(await self.memory.list_app_turns("app-1"))
        self.assertEqual([t["user_message"] for t in turns], [MESSAGE, ""])
        self.assertEqual(
            [t["agent_response"] for t in turns], ["Three emails.", "Journal updated."]
        )
        self.assertNotIn("root_request_id", turns[0])
        text = render_board(await self.memory.read_entries("s-1"))
        self.assertEqual(text.count(MESSAGE), 1)
        self.assertIn("(journal's part: Add the emails in entry 1)", text)


if __name__ == "__main__":
    unittest.main()
