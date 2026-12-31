"""A decision agent's request: one decision call, then the reply.

An agent whose spec's ``build_decider()`` returns a provider runs no agent
loop and calls no LLM. Each request:

1. reads the board, for a request the companion routed, and records the
   position read (``mash.context_load.end``). It keeps the latest summary and
   the last ``decision_board_messages()`` entries.
2. builds the request in code: ``spec.build_decision_request(message, board)``.
3. sends it to the decider and records the response (``chat.end`` with dedupe
   key ``decision.completed``): its ``to_dict()`` and the text rendered from it.
4. saves the turn and completes the request with that text, and the response
   as ``structured_output``.

A recovered request reads ``decision.completed`` back and doesn't call the
model again. A request that asks for its own structured output fails: a
decision agent's structured output is always its decision response.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ...core.context import Context, Response
from ...core.llm.decisions import DecisionRequest, DecisionResponse, render_answers
from ...logging import bound_trace_id
from ...memory.board import split_open_request
from ...otel import semconv
from ..context import decision_board, open_request_text, request_loop
from ..errors import retry_transient
from ..events import RuntimeEvent, RuntimeEventType
from ..events.types import EndStatus
from ..requests import append_runtime_event, is_conversation_request
from .steps import _persist_turn_payload, complete_request, start_request_trace

if TYPE_CHECKING:
    from .loop import RequestRun

DECISION_KEY = "decision"


class DecisionStructuredOutputError(RuntimeError):
    """The request asked a decision agent for its own structured output."""

    retryable = False
    error_code = "invalid_request"


def decision_attributes(decider: Any) -> dict[str, Any]:
    return {
        semconv.GEN_AI_OPERATION_NAME: semconv.OP_CHAT,
        semconv.GEN_AI_PROVIDER_NAME: str(getattr(decider, "provider_name", "unknown")),
        semconv.GEN_AI_REQUEST_MODEL: str(decider.model),
        semconv.MASH_MODEL_KIND: semconv.MODEL_KIND_DECISION,
    }


def _recorded(events: list[RuntimeEvent], dedupe_key: str) -> RuntimeEvent | None:
    return next((e for e in events if e.dedupe_key == dedupe_key), None)


class DecisionRun:
    """One decision agent request, over its ``RequestRun``."""

    def __init__(self, run: "RequestRun") -> None:
        self.run = run
        self.runtime = run.runtime
        self.events: list[RuntimeEvent] = []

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

    async def _load_board(self) -> list[dict[str, Any]]:
        """The board, for a request the companion routed; the position read is recorded."""
        run = self.run
        conversation = is_conversation_request(run.request_metadata)
        loaded = _recorded(self.events, "context.loaded")
        if loaded is not None:
            board = (loaded.payload or {}).get("board")
            if not conversation or not isinstance(board, dict):
                return []
            return await self.runtime.store.read_board(run.session_id, up_to=int(board.get("up_to") or 0))
        payload: dict[str, Any] = {"status": EndStatus.OK.value}
        entries: list[dict[str, Any]] = []
        if conversation:
            entries = await self.runtime.store.read_board(run.session_id)
            payload["board"] = {"up_to": max((int(e["seq"]) for e in entries), default=0)}
        await self._append(RuntimeEventType.CONTEXT_LOAD_END.value, "context.loaded", payload)
        return entries

    async def _decide(self) -> dict[str, Any]:
        """The decision, recorded on ``chat.end``: ``{"text", "response"}``."""
        done = _recorded(self.events, f"{DECISION_KEY}.completed")
        if done is not None:
            return dict((done.payload or {}).get("output") or {})
        spec = self.runtime.definition
        decider = self.runtime.decider
        entries = await self._load_board()
        root_request_id, task = request_loop(self.run.request_metadata)
        finished, steps = split_open_request(entries, root_request_id)
        board = decision_board(finished, spec.decision_board_messages())
        request = spec.build_decision_request(
            open_request_text(self.run.message, steps, task=task), board
        )
        if not isinstance(request, DecisionRequest):
            raise RuntimeError("build_decision_request() must return a DecisionRequest")
        if not request.questions:
            raise RuntimeError("build_decision_request() asked no questions")
        attributes = decision_attributes(decider)
        await self._append(
            RuntimeEventType.CHAT_START.value,
            f"{DECISION_KEY}.started",
            {"attributes": attributes},
            loop_index=0,
            step_key="chat.start.0",
        )
        response = await retry_transient(lambda: decider.decide(request))
        if not isinstance(response, DecisionResponse):
            raise RuntimeError("the decider must return a DecisionResponse")
        missing = [name for name in request.questions if name not in response.answers]
        if missing:
            raise RuntimeError(f"the decision has no answer for {', '.join(missing)}")
        output = {"text": render_answers(request, response), "response": response.to_dict()}
        input_tokens = int(response.usage.input_tokens or 0)
        usage = {"input": input_tokens, "output": int(response.usage.output_tokens or 0)}
        recorded = await self._append(
            RuntimeEventType.CHAT_END.value,
            f"{DECISION_KEY}.completed",
            {
                "status": EndStatus.OK.value,
                "output": output,
                "token_usage": usage,
                "context_tokens": int(response.usage.context_tokens or input_tokens),
                "attributes": {**attributes, **semconv.usage_attributes(usage)},
            },
            loop_index=0,
            step_key="chat.end.0",
        )
        self.events.append(recorded)
        return output

    async def decide(self) -> None:
        run = self.run
        if run.request_metadata.get("structured_output_request"):
            raise DecisionStructuredOutputError(
                f"agent '{self.runtime.agent_id}' answers with a decision model: its "
                "structured output is its decision, so a request can't ask for its own"
            )
        self.events = await self.runtime.runtime_store.list_request_events(run.request_id)
        output = await self._decide()
        done = _recorded(self.events, f"{DECISION_KEY}.completed")
        payload = (done.payload if done else None) or {}
        text = str(output.get("text") or "")
        response = Response(text=text, context=Context(system_prompt=""))
        response.metadata["trace_id"] = str(run.trace_id)
        response.metadata["token_usage"] = dict(payload.get("token_usage") or {})
        response.metadata["structured_output"] = dict(output.get("response") or {})
        run._check_cancelled()
        turn_payload = await _persist_turn_payload(
            self.runtime,
            message=run.message,
            session_id=run.session_id,
            response=response,
            signals={},
            context_tokens=int(payload.get("context_tokens") or 0),
            extra_metadata=run.request_metadata,
        )
        run._check_cancelled()
        await complete_request(
            self.runtime, run.request_id, run.session_id, str(run.trace_id), turn_payload
        )


async def run_decision(run: "RequestRun") -> None:
    """Run the decision agent request ``run``: its whole life, new or recovered."""
    run.trace_id = await start_request_trace(
        run.runtime, run.request_id, run.session_id, run.message
    )
    with bound_trace_id(run.trace_id):
        await DecisionRun(run).decide()


__all__ = ["DECISION_KEY", "DecisionStructuredOutputError", "decision_attributes", "run_decision"]
