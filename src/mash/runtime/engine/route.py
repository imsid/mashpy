"""The companion's request: route one message, or answer it, then stop.

The companion runs no agent loop and has no tools. It decides which agent
works on a message next; each decision is one request that ends without
waiting for the agent. A decision that isn't ``final`` gets the agent's result
back: the host starts the next one when the agent's request ends
(``mash.sessions.loop``), and it reads the loop's board entries as the steps
so far. A decision does one of:

- a named agent (``route_to`` in the request metadata, from an event posted
  with ``agent_id`` or a CLI ``@agent``): hand the message to that agent, with
  no board read and no model call (``picked_by`` ``caller``)
- a workflow run's or schedule's exit event (``source`` ``workflow``): hand it
  to the workflow manager, which reports on it, with no board read and no
  model call (``picked_by`` ``workflow``)
- anything else: read the board and record the position read
  (``mash.context_load.end``), then have the companion spec's ``decide``
  choose (by default one structured output call). Its input
  is the system prompt built from the spec's instructions, the host's
  visible members and the app's Cortex profile, the board as messages and the new message; its decision
  is recorded as ``{"route", "task", "final", "answer"}``, with each route's ``probabilities``
  when a decision model chose. A visible member agent id hands the message to
  that agent (``picked_by`` ``companion``); ``companion`` writes the
  companion's board entry and ends with the answer as its text.

A companion with a decider (``build_decider()``) makes a decision call
instead of an LLM call: its request is the board's latest summary and last
``decision_board_messages()`` entries, the new message, the route question and
whether the route is final.

Each model call ``decide`` makes through ``ctx.llm`` or ``ctx.decider`` is
its own step: call ``n`` is ``chat.start``/``chat.end`` at loop index ``n``,
with the kind, provider and model of the call that made it and its usage, so
a decision call counts as decision tokens and an LLM call doesn't.

A handoff starts the agent's request in this session with the message
unchanged, an id derived from this request's and a parent of kind
``conversation`` whose ``route`` lands in the agent's board entry, then ends
with ``routed`` (agent and request) in its response metadata. The host
follows the routed request for the event; the routed request writes the
entry. The board is compacted after a turn ends, not here (``EventService``).

The decision is recorded on the last step's ``mash.step.end`` (dedupe key
``route.completed``; loop index 0 when ``decide`` made no call), and the routed
request's id is derived from the companion's, so a recovered request reads
its choice back and gets back the request it started instead of repeating
either.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from ...core.context import Message, MessageRole
from ...logging import bound_trace_id
from ...memory.board import entry_task, entry_tokens, split_open_request
from ...otel import semconv
from ..context import (
    DECIDE_LAST,
    DECIDE_NEXT,
    _blocks,
    board_messages,
    decision_board,
    open_request_text,
    step_result,
)
from ..errors import retry_transient
from ..events import RuntimeEvent, RuntimeEventType
from ..events.types import EndStatus
from ..host.directory import append_context_block
from ..requests import SOURCE_WORKFLOW, app_id_from_request_metadata, append_runtime_event
from .decision import decision_attributes
from .steps import complete_request, start_request_trace

if TYPE_CHECKING:
    from .loop import RequestRun

# A routed request's id is derived from the companion's, so a recovered
# companion request resubmits the same id and gets back the request it started.
ROUTE_NAMESPACE = uuid.UUID("9d3e7b21-6a4f-4c58-b0e2-7f1a3c9d5e86")

ROUTE_KEY = "route"


def routed_request_id(request_id: str) -> str:
    """The id of the agent request the companion's ``request_id`` routes to."""
    return str(uuid.uuid5(ROUTE_NAMESPACE, f"{request_id}:route"))


def decision_request_id(root_request_id: str, step: int) -> str:
    """The id of a loop's companion request ``step``; the first is the root."""
    if step == 1:
        return root_request_id
    return str(uuid.uuid5(ROUTE_NAMESPACE, f"{root_request_id}:decision:{step}"))


def _recorded(events: list[RuntimeEvent], dedupe_key: str) -> RuntimeEvent | None:
    return next((e for e in events if e.dedupe_key == dedupe_key), None)


def _usage(usage: Any) -> dict[str, int]:
    """A call's usage as ``input``/``output``/``cache_*``/``reasoning`` and ``context``."""
    input_tokens = int(getattr(usage, "input_tokens", None) or 0)
    output_tokens = int(getattr(usage, "output_tokens", None) or 0)
    context = getattr(usage, "context_tokens", None)
    counts = {
        "input": input_tokens,
        "output": output_tokens,
        "cache_read": int(getattr(usage, "cache_read_tokens", None) or 0),
        "cache_write": int(getattr(usage, "cache_write_tokens", None) or 0),
        "context": int(context) if context is not None else input_tokens + output_tokens,
    }
    reasoning = getattr(usage, "reasoning_tokens", None)
    if reasoning is not None:
        counts["reasoning"] = int(reasoning)
    return counts


def _llm_attributes(llm: Any) -> dict[str, Any]:
    return {
        semconv.GEN_AI_OPERATION_NAME: semconv.OP_CHAT,
        semconv.GEN_AI_PROVIDER_NAME: str(getattr(llm, "provider_name", "unknown")),
        semconv.GEN_AI_REQUEST_MODEL: str(llm.model),
    }


def _loop_step(step_type: Any, entry: dict[str, Any]) -> Any:
    text, failed = step_result(entry)
    return step_type(
        agent_id=str(entry.get("agent_id") or ""),
        entry=int(entry.get("seq") or 0),
        text=text,
        task=entry_task(entry),
        failed=failed,
    )


class _Calls:
    """The model calls one ``decide`` makes, each recorded as its own step.

    Call ``n`` is step ``n``: ``chat.start`` and ``chat.end`` with the
    attributes of the provider that made it and its usage. A step ends
    (``mash.step.end``) when the next call starts; the last one ends with the
    decision (``finish``).
    """

    def __init__(self, router: "Router") -> None:
        self.router = router
        self.count = 0
        self.context_tokens = 0
        self._step_started: float | None = None

    async def _end_step(self, dedupe_key: str, extra: dict[str, Any]) -> RuntimeEvent:
        index = max(self.count - 1, 0)
        started = self._step_started
        duration_ms = int((time.time() - started) * 1000) if started is not None else 0
        return await self.router._append(
            RuntimeEventType.STEP_END.value,
            dedupe_key,
            {
                "status": EndStatus.OK.value,
                "duration_ms": duration_ms,
                **extra,
                "attributes": {semconv.MASH_LOOP_INDEX: index},
            },
            loop_index=index,
            step_key=f"mash.step.end.{index}",
        )

    async def record(self, attributes: dict[str, Any], call: Callable[[], Awaitable[Any]]) -> Any:
        """Make one model call through ``call`` and record it as the next step."""
        if self.count:
            await self._end_step(f"{ROUTE_KEY}.call.{self.count - 1}.step", {})
        index = self.count
        self.count += 1
        self._step_started = time.time()
        await self.router._append(
            RuntimeEventType.CHAT_START.value,
            f"{ROUTE_KEY}.call.{index}.started",
            {"attributes": attributes},
            loop_index=index,
            step_key=f"chat.start.{index}",
        )
        started = time.monotonic()
        try:
            response = await call()
        except Exception as exc:
            await self.router._append(
                RuntimeEventType.CHAT_END.value,
                f"{ROUTE_KEY}.call.{index}.completed",
                {
                    "status": EndStatus.ERROR.value,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                    "error": str(exc),
                    "attributes": {**attributes, semconv.ERROR_TYPE: type(exc).__name__},
                },
                loop_index=index,
                step_key=f"chat.end.{index}",
            )
            raise
        usage = _usage(getattr(response, "usage", None))
        self.context_tokens = usage.pop("context")
        await self.router._append(
            RuntimeEventType.CHAT_END.value,
            f"{ROUTE_KEY}.call.{index}.completed",
            {
                "status": EndStatus.OK.value,
                "duration_ms": int((time.monotonic() - started) * 1000),
                "context_tokens": self.context_tokens,
                "attributes": {**attributes, **semconv.usage_attributes(usage)},
            },
            loop_index=index,
            step_key=f"chat.end.{index}",
        )
        return response

    async def finish(self, output: dict[str, Any]) -> RuntimeEvent:
        """End the last step with the decision: ``route.completed``."""
        return await self._end_step(
            f"{ROUTE_KEY}.completed",
            {"output": output, "context_tokens": self.context_tokens},
        )


class _RecordedLLM:
    """The companion's LLM, as ``decide`` sees it: each ``send`` is recorded."""

    def __init__(self, llm: Any, calls: _Calls) -> None:
        self._llm = llm
        self._calls = calls

    def __getattr__(self, name: str) -> Any:
        return getattr(self._llm, name)

    async def send(self, request: Any) -> Any:
        return await self._calls.record(_llm_attributes(self._llm), lambda: self._llm.send(request))


class _RecordedDecider:
    """The companion's decider, as ``decide`` sees it: each ``decide`` is recorded."""

    def __init__(self, decider: Any, calls: _Calls) -> None:
        self._decider = decider
        self._calls = calls

    def __getattr__(self, name: str) -> Any:
        return getattr(self._decider, name)

    async def decide(self, request: Any) -> Any:
        return await self._calls.record(
            decision_attributes(self._decider), lambda: self._decider.decide(request)
        )


class Router:
    """One companion request's route, over its ``RequestRun``."""

    def __init__(self, run: "RequestRun") -> None:
        from mash.agents.companion import COMPANION_AGENT_ID
        from mash.agents.workflow_manager import WORKFLOW_MANAGER_AGENT_ID

        self.run = run
        self.runtime = run.runtime
        self.metadata = run.request_metadata
        self.root_request_id = str(self.metadata.get("root_request_id") or run.request_id)
        self.step = int(self.metadata.get("step") or 1)
        self.access = self.runtime.get_host_access()
        # The host's members, from the host this process built: every agent
        # the app added and the workflow manager, and the workflows it runs.
        members = self.access.members() if self.access is not None else {}
        self.agent_ids = [str(a) for a in members.get("agents") or []]
        self.workflow_ids = [str(w) for w in members.get("workflows") or []]
        self.companion_id = COMPANION_AGENT_ID
        self.manager_id = WORKFLOW_MANAGER_AGENT_ID
        self.events: list[RuntimeEvent] = []

    # --- events ----------------------------------------------------------------

    async def _append(self, event_type: str, dedupe_key: str, payload: dict[str, Any], **kw: Any) -> RuntimeEvent:
        run = self.run
        return await append_runtime_event(
            self.runtime,
            RuntimeEvent(
                request_id=run.request_id,
                agent_id=self.runtime.agent_id,
                trace_id=run.trace_id,
                session_id=run.session_id,
                event_type=event_type,
                dedupe_key=dedupe_key,
                payload=payload,
                **kw,
            ),
        )

    async def _complete(self, text: str, metadata: dict[str, Any] | None = None) -> None:
        run = self.run
        await complete_request(
            self.runtime,
            run.request_id,
            run.session_id,
            str(run.trace_id),
            {
                "trace_id": run.trace_id,
                "response": {"text": text, "signals": {}, "metadata": dict(metadata or {})},
            },
        )

    # --- the route ---------------------------------------------------------------

    async def route(self) -> None:
        from mash.agents.companion.routing import COMPANION

        if self.access is None or self.manager_id not in self.agent_ids:
            raise RuntimeError("the companion routes only on a host, to its member agents")
        # The poster named the agent: hand the message to it.
        route_to = self.metadata.get("route_to")
        if route_to:
            if route_to not in self.agent_ids:
                raise RuntimeError(f"agent '{route_to}' is not one of the host's agents")
            await self._hand_off(str(route_to), "caller")
            return
        # A run's or schedule's exit event goes to the workflow manager, which
        # reports on it.
        if self.metadata.get("source") == SOURCE_WORKFLOW:
            await self._hand_off(self.manager_id, "workflow")
            return
        self.events = await self.runtime.runtime_store.list_request_events(self.run.request_id)
        output = await self._decide()
        choice = str(output.get("route") or "")
        if choice == COMPANION:
            answer = str(output.get("answer") or "").strip()
            if not answer:
                raise RuntimeError("the companion chose to answer but wrote no answer")
            # A cancel saves the message as cancelled; no answer follows it.
            self.run._check_cancelled()
            await self._write_answer(answer)
            self.run._check_cancelled()
            await self._complete(answer)
            return
        await self._hand_off(
            choice,
            "companion",
            task=str(output.get("task") or ""),
            final=bool(output.get("final", True)),
        )

    async def _load_board(self) -> list[dict[str, Any]]:
        """Read the board and record the position read."""
        run = self.run
        store = self.runtime.store
        loaded = _recorded(self.events, "context.loaded")
        if loaded is not None:
            up_to = int(((loaded.payload or {}).get("board") or {}).get("up_to") or 0)
            return await store.read_board(run.session_id, up_to=up_to)
        entries = await store.read_board(run.session_id)
        up_to = max((int(e["seq"]) for e in entries), default=0)
        await self._append(
            RuntimeEventType.CONTEXT_LOAD_END.value,
            "context.loaded",
            {"status": EndStatus.OK.value, "board": {"up_to": up_to}},
        )
        return entries

    def _workflows(self) -> list[Any]:
        workflows = []
        for workflow_id in self.workflow_ids:
            workflow = self.access.get_workflow(workflow_id)
            if workflow is None:
                raise RuntimeError(f"workflow '{workflow_id}' is not registered in this process")
            workflows.append(workflow)
        return workflows

    async def _system_prompt(self, instructions: str, agents: list[tuple[str, Any]]) -> str:
        """The host's prompt, then the app's Cortex profile when it has one.

        The profile goes last: the text before it is the same for every app.
        """
        from mash.agents.companion.routing import system_prompt

        prompt = system_prompt(instructions, agents, self._workflows(), manager_id=self.manager_id)
        cortex = self.runtime.get_cortex()
        app_id = app_id_from_request_metadata(self.metadata)
        if cortex is None or not app_id:
            return prompt
        return append_context_block(prompt, await cortex.profile_block(app_id, search=False))

    async def _decide(self) -> dict[str, Any]:
        """The companion's decision, recorded on ``route.completed``: ``{"route", "answer"}``.

        The spec's ``decide`` makes it from the system prompt, the board and
        the new message. A recovered request reads the recorded output and
        doesn't call ``decide`` again.
        """
        from mash.agents.companion import Answer, DecideContext, LoopStep, Route
        from mash.agents.companion.routing import (
            COMPANION,
            FINAL_QUESTION,
            ROUTE_QUESTION,
            companion_reply,
            final_question,
            route_choices,
            route_question,
            visible,
        )
        from mash.core.llm.decisions import DecisionRequest

        done = _recorded(self.events, f"{ROUTE_KEY}.completed")
        if done is not None:
            return dict((done.payload or {}).get("output") or {})
        entries = await self._load_board()
        spec = self.runtime.definition
        # Step n decides after n - 1 agent requests.
        last = self.step > spec.max_agent_runs()
        finished, step_entries = split_open_request(entries, self.root_request_id)
        message = open_request_text(
            self.run.message, step_entries, ask=DECIDE_LAST if last else DECIDE_NEXT
        )
        steps = tuple(_loop_step(LoopStep, entry) for entry in step_entries)
        messages, pending = board_messages(finished)
        messages.append(Message(role=MessageRole.USER, content=_blocks(pending, message)))
        decider = self.runtime.decider
        calls = _Calls(self)
        agents = [(a, self.access.get_agent_metadata(a)) for a in self.agent_ids]
        offered = [] if last else agents
        routes = route_choices(a for a, _ in visible(offered))
        route_request = None
        if decider is not None:
            board = decision_board(finished, spec.decision_board_messages())
            board.append(Message(role=MessageRole.USER, content=message))
            route_request = DecisionRequest(
                input=board,
                questions={
                    ROUTE_QUESTION: route_question(
                        spec.instructions(),
                        offered,
                        self._workflows(),
                        manager_id=self.manager_id,
                    ),
                    FINAL_QUESTION: final_question(offered),
                },
            )
        decision = await spec.decide(
            DecideContext(
                message=self.run.message,
                board=messages,
                system_prompt=await self._system_prompt(spec.instructions(), agents),
                routes=routes,
                llm=_RecordedLLM(self.runtime.agent.llm, calls),
                config=self.runtime.agent.config,
                decider=_RecordedDecider(decider, calls) if decider is not None else None,
                route_request=route_request,
                # A decision model writes no text: once an agent has replied,
                # that reply is the answer.
                companion_reply=next(
                    (s.text for s in reversed(steps) if not s.failed), companion_reply(agents)
                ),
                steps=steps,
            )
        )
        if isinstance(decision, Answer):
            output = {"route": COMPANION, "task": "", "final": True, "answer": decision.text}
        elif isinstance(decision, Route):
            # A structured output is one agent's reply, so its route ends the loop.
            final = decision.final or bool(self.metadata.get("structured_output_request"))
            # An agent with the whole message gets it unchanged.
            task = "" if final and self.step == 1 else decision.task.strip()
            output = {"route": decision.agent_id, "task": task, "final": final, "answer": ""}
        else:
            raise RuntimeError("the companion's decide must return a Route or an Answer")
        if decision.probabilities is not None:
            output["probabilities"] = dict(decision.probabilities)
        if output["route"] not in routes:
            raise RuntimeError(f"the companion answered '{output['route']}', which is not a route")
        recorded = await calls.finish(output)
        self.events.append(recorded)
        return output

    async def _write_answer(self, text: str) -> None:
        """Write the companion's board entry: the message and its answer.

        Saved again on a recovered request, it inserts nothing.
        """
        run = self.run
        done = _recorded(self.events, f"{ROUTE_KEY}.completed")
        context = int(((done.payload if done else None) or {}).get("context_tokens") or 0)
        metadata: dict[str, Any] = {"root_request_id": self.root_request_id, "step": self.step}
        if self.metadata.get("source"):
            metadata["source"] = self.metadata["source"]
        await self.runtime.store.append_entry(
            trace_id=str(run.trace_id),
            session_id=run.session_id,
            agent_id=self.companion_id,
            user_message=run.message,
            agent_response=text,
            signals={},
            context_tokens=context,
            tokens=entry_tokens(
                agent_id=self.companion_id,
                user_message=run.message,
                agent_response=text,
                metadata=metadata,
            ),
            metadata=metadata,
            app_id=app_id_from_request_metadata(self.metadata),
        )

    async def _hand_off(
        self, agent_id: str, picked_by: str, *, task: str = "", final: bool = True
    ) -> None:
        """Start ``agent_id``'s request with the message unchanged, and end with
        ``routed``. The agent's part and whether its result comes back go on
        the request's ``route``."""
        run = self.run
        metadata = self.metadata
        request_id = routed_request_id(run.request_id)
        route: dict[str, Any] = {"choice": agent_id, "picked_by": picked_by, "final": final}
        if task:
            route["task"] = task
        parent: dict[str, Any] = {
            "kind": "conversation",
            "request_id": run.request_id,
            "agent_id": self.companion_id,
            "session_id": run.session_id,
            "started_by": self.companion_id,
            "parent_request_id": self.root_request_id,
            "root_request_id": self.root_request_id,
            "step": self.step,
            "route": route,
        }
        if metadata.get("event_session_id"):
            parent["event_session_id"] = metadata["event_session_id"]
        if metadata.get("source"):
            parent["source"] = metadata["source"]
        client = self.access.get_client(agent_id)

        async def post() -> None:
            async with run.handoff:
                # A cancel that came while the companion decided stops it here,
                # before it starts a request no one would cancel.
                run._check_cancelled()
                await client.post_request(
                    run.message,
                    session_id=run.session_id,
                    structured_output=metadata.get("structured_output_request"),
                    metadata=metadata.get("metadata") or None,
                    request_id=request_id,
                    context=metadata.get("context"),
                    parent=parent,
                )

        await retry_transient(post)
        await self._complete(
            "",
            {
                "routed": {
                    "agent_id": agent_id,
                    "request_id": request_id,
                    "picked_by": picked_by,
                    "final": final,
                }
            },
        )


async def run_route(run: "RequestRun") -> None:
    """Route the companion request ``run``: its whole life, new or recovered."""
    run.trace_id = await start_request_trace(
        run.runtime, run.request_id, run.session_id, run.message
    )
    with bound_trace_id(run.trace_id):
        await Router(run).route()


__all__ = ["Router", "decision_request_id", "routed_request_id", "run_route"]
