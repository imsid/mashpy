"""Context, board, and payload helpers for the runtime."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any, Optional

from ..core.context import (
    Action,
    ActionType,
    Context,
    Message,
    MessageRole,
    Response,
    ToolCall,
)
from ..core.context import ToolResult as ContextToolResult
from ..memory.failed_turns import format_unanswered_request, is_failed_turn, is_unanswered_turn
from ..memory.board import (
    board_label,
    compact_board,
    entry_request,
    entry_task,
    split_open_request,
)
from ..memory.store import BOARD_SUMMARY
from ..otel import semconv
from ..tools.tool_results import context_content
from . import sessions
from .events import RuntimeEvent, RuntimeEventType
from .events.types import EndStatus
from .requests import append_runtime_event
from .factory import is_companion

if TYPE_CHECKING:
    from .service import AgentRuntime


async def get_history_turns(
    self: "AgentRuntime",
    session_id: str,
    *,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    return await sessions.history_turns(
        self.store, agent_id=self.agent_id, session_id=session_id, limit=limit
    )


async def list_sessions(self: "AgentRuntime", *, limit: int) -> list[dict[str, Any]]:
    return await sessions.list_sessions(self.store, agent_id=self.agent_id, limit=limit)


async def get_session_signals(
    self: "AgentRuntime",
    session_id: str,
    *,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    return await sessions.session_signals(
        self.store, agent_id=self.agent_id, session_id=session_id, limit=limit
    )


async def get_context_tokens(
    self: "AgentRuntime",
    session_id: str | None = None,
) -> int:
    """The size of the session's latest turn's context, in tokens."""
    session_id_value = str(session_id or self.session_id).strip()
    if not session_id_value:
        raise ValueError("session_id is required")
    return await sessions.context_tokens(
        self.store, agent_id=self.agent_id, session_id=session_id_value
    )


async def compact_session(
    self: "AgentRuntime",
    session_id: str | None = None,
    *,
    reason: str = "manual",
) -> tuple[Optional[str], Optional[str]]:
    """Write the conversation's board summary; its text and trace id.

    Only the companion compacts: its session is a conversation, and its board
    gets a summary entry. Other agents keep no history to compact. ``auto``
    writes it only when the board reached ``compaction_token_threshold``; the
    host asks for that after each turn ends. ``manual`` writes it whatever
    the size. The summary's model call is recorded as a ``chat.end`` in the
    summary's trace and session.
    """
    session_id_value = str(session_id or self.session_id).strip()
    if not session_id_value:
        raise ValueError("session_id is required")
    if not is_companion(self):
        raise ValueError(
            f"agent '{self.agent_id}' has no history to compact; only the companion "
            "compacts a conversation's board"
        )
    trace_id = str(uuid.uuid4())
    entry = await compact_board(
        self.store,
        self.agent.llm,
        session_id=session_id_value,
        agent_id=self.agent_id,
        trace_id=trace_id,
        threshold=self.agent.config.compaction_token_threshold,
        max_tokens=self.agent.config.max_tokens,
        temperature=self.agent.config.compaction_temperature,
        prompt=self.definition.compaction_prompt(),
        reason=reason,
    )
    if entry is None:
        return "", ""
    await _record_summary_call(self, session_id_value, trace_id, entry)
    return str(entry["agent_response"]), trace_id


async def _record_summary_call(
    self: "AgentRuntime", session_id: str, trace_id: str, entry: dict[str, Any]
) -> None:
    """The summary's model call as a ``chat.end`` event: its model, tokens and time."""
    meta = entry.get("metadata") or {}
    usage = dict(meta.get("usage") or {})
    llm = self.agent.llm
    await append_runtime_event(
        self,
        RuntimeEvent(
            request_id=None,
            agent_id=self.agent_id,
            trace_id=trace_id,
            session_id=session_id,
            event_type=RuntimeEventType.CHAT_END.value,
            dedupe_key=None,
            loop_index=0,
            payload={
                "status": EndStatus.OK.value,
                "phase": "board_summary",
                "duration_ms": int(meta.get("duration_ms") or 0),
                "board_summary": {"seq": entry.get("seq"), "covers": meta.get("covers")},
                "attributes": {
                    semconv.GEN_AI_OPERATION_NAME: semconv.OP_CHAT,
                    semconv.GEN_AI_PROVIDER_NAME: str(getattr(llm, "provider_name", "unknown")),
                    semconv.GEN_AI_REQUEST_MODEL: str(meta.get("model") or llm.model),
                    **semconv.usage_attributes(usage),
                },
            },
        ),
    )


def build_request_context(
    self: "AgentRuntime", message: str, *, system_prompt: Any = None
) -> Context:
    """The context of a request outside a conversation: its system prompt and
    message. A request the companion routed reads the board instead
    (``build_board_context``)."""
    context = Context(
        system_prompt=system_prompt if system_prompt is not None else self.system_prompt
    )
    context.add_user_message(message)
    return context


def _blocks(*parts: str) -> str:
    return "\n\n".join(part for part in parts if part)


def last_entries(entries: list[dict[str, Any]], count: int | None) -> list[dict[str, Any]]:
    """The board's latest summary, when it has one, and its last ``count``
    other entries; every entry when ``count`` is ``None``."""
    if count is None:
        return list(entries)
    summaries = [e for e in entries if (e.get("metadata") or {}).get("type") == BOARD_SUMMARY]
    others = [e for e in entries if (e.get("metadata") or {}).get("type") != BOARD_SUMMARY]
    return [*summaries[-1:], *(others[-count:] if count > 0 else [])]


def decision_board(entries: list[dict[str, Any]], count: int | None) -> list[Message]:
    """The board a decision request reads, as messages: the latest summary and
    the last ``count`` entries. A failed or cancelled entry's note that would go before the
    next user message ends the list as a user message of its own."""
    messages, pending = board_messages(last_entries(entries, count))
    if pending:
        messages.append(Message(role=MessageRole.USER, content=pending))
    return messages


def board_messages(entries: list[dict[str, Any]]) -> tuple[list[Message], str]:
    """The board as messages, and the text that goes before the next user message.

    Each entry is a user message headed by its label, then its reply. A
    failed or cancelled entry has no reply; its label and what happened go
    before the next user message. Labels sit only in user messages, so the model does not copy them
    into its replies.
    """
    messages: list[Message] = []
    pending = ""
    for entry in entries:
        meta = entry.get("metadata") or {}
        label = board_label(entry)
        user_text = entry_request(entry)
        reply = str(entry.get("agent_response") or "")
        source = {"source": "board", "seq": entry.get("seq"), "trace_id": entry.get("trace_id")}
        if is_unanswered_turn(entry):
            pending = _blocks(pending, label, format_unanswered_request({**entry, "user_message": user_text}))
            continue
        if meta.get("type") == BOARD_SUMMARY:
            user_text = ""
        messages.append(
            Message(
                role=MessageRole.USER,
                content=_blocks(pending, f"{label}\n{user_text}".strip()),
                metadata=dict(source),
            )
        )
        pending = ""
        if reply:
            messages.append(
                Message(
                    role=MessageRole.ASSISTANT,
                    content=reply,
                    metadata={**source, "summary": meta.get("type") == BOARD_SUMMARY},
                )
            )
    return messages, pending


DECIDE_NEXT = "Decide the next step."
DECIDE_LAST = "No more agents can work on this message. Reply to the user now, with what you have."


def step_result(entry: dict[str, Any]) -> tuple[str, bool]:
    """A step's reply and False, or its error and True when it failed."""
    if not is_failed_turn(entry):
        return str(entry.get("agent_response") or ""), False
    error = (entry.get("metadata") or {}).get("error") or {}
    return str(error.get("error") or error.get("error_code") or "unknown error"), True


def open_request_text(
    message: str, steps: list[dict[str, Any]], *, task: str = "", ask: str = ""
) -> str:
    """The message a request answers, with what its loop did so far.

    ``steps`` are the loop's board entries. ``task`` is the agent's part, and
    ``ask`` what a companion decision is asked once there are steps. With no
    step and no task it is the user's message unchanged.
    """
    parts = [message]
    if steps:
        lines = ["Steps so far:"]
        for number, entry in enumerate(steps, 1):
            head = f"{number}. {entry.get('agent_id')} (entry {entry.get('seq')})"
            if entry_task(entry):
                head += f", task: {entry_task(entry)}"
            text, failed = step_result(entry)
            lines += [head, f"{'Failed' if failed else 'Result'}: {text}"]
        parts.append("\n".join(lines))
        if ask:
            parts.append(ask)
    if task:
        parts.append(f"Your part: {task}")
    return _blocks(*parts)


def request_loop(request_metadata: dict[str, Any] | None) -> tuple[str | None, str]:
    """A routed request's loop and its agent's part: ``(root_request_id, task)``."""
    metadata = request_metadata or {}
    route = metadata.get("route")
    task = str(route.get("task") or "") if isinstance(route, dict) else ""
    return metadata.get("root_request_id"), task


async def build_board_context(
    self: "AgentRuntime",
    session_id: str,
    message: str,
    *,
    system_prompt: Any = None,
    up_to: int | None = None,
    request_metadata: dict[str, Any] | None = None,
) -> tuple[Context, int]:
    """The context of a request the companion routed, and the board position it read.

    The board is the latest summary and every entry after it, in full, each
    labelled with its number and author; there is no turn window. The
    position is the number of the last entry read, 0 for an empty board.
    The entries of the request's own loop are not history: they go with the
    message, as its steps so far. With ``up_to``, the board as it was at that position: a recovered request
    rebuilds the context its context load recorded.
    """
    context = Context(
        system_prompt=system_prompt if system_prompt is not None else self.system_prompt
    )
    entries = await self.store.read_board(session_id, up_to=up_to)
    root_request_id, task = request_loop(request_metadata)
    finished, steps = split_open_request(entries, root_request_id)
    messages, pending = board_messages(finished)
    context.messages.extend(messages)
    context.add_user_message(_blocks(pending, open_request_text(message, steps, task=task)))
    position = up_to if up_to is not None else max((e["seq"] for e in entries), default=0)
    return context, int(position)


async def build_context_payload(
    self: "AgentRuntime",
    *,
    session_id: str,
    message: str,
    system_prompt: Any = None,
    conversation: bool = False,
    request_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The request's context and what its context load records.

    A request the companion routed (``conversation``) reads the board and
    records the position it read. Any other request starts from its system
    prompt and message.
    """
    if conversation:
        context, position = await build_board_context(
            self,
            session_id,
            message,
            system_prompt=system_prompt,
            request_metadata=request_metadata,
        )
        return {"context": serialize_context(context), "board": {"up_to": position}}
    context = build_request_context(self, message, system_prompt=system_prompt)
    return {"context": serialize_context(context)}


def action_from_payload(payload: dict[str, Any]) -> Action:
    action_type = str(payload.get("action_type") or "")
    if action_type == ActionType.TOOL_CALL.value:
        tool_calls = [
            ToolCall(
                id=str(item.get("id") or ""),
                name=str(item.get("name") or ""),
                arguments=dict(item.get("arguments") or {}),
            )
            for item in payload.get("tool_calls", [])
            if isinstance(item, dict)
        ]
        return Action.from_tool_calls(tool_calls, metadata=dict(payload or {}))
    if action_type == ActionType.RESPONSE.value:
        return Action.from_response(
            str(payload.get("assistant_text") or ""),
            metadata=dict(payload or {}),
        )
    return Action.finish(metadata=dict(payload or {}))


def tool_calls_from_action_payload(
    payload: dict[str, Any],
) -> list[ToolCall]:
    return action_from_payload(payload).tool_calls


def result_payloads_to_context_results(
    payloads: list[dict[str, Any]],
    *,
    limit: int,
) -> list[ContextToolResult]:
    """The results as the context holds them: a long saved one as a note naming its file.

    The payloads keep the full content, which ``execute_tool.end`` stores.
    """
    results: list[ContextToolResult] = []
    for payload in payloads:
        result_payload = dict(payload.get("result") or {})
        result_metadata = dict(result_payload.get("metadata") or {})
        tool_name = payload.get("tool_name")
        if tool_name is not None:
            result_metadata["tool_name"] = str(tool_name)
        tool_call_id = str(payload.get("tool_call_id") or "")
        results.append(
            ContextToolResult(
                tool_call_id=tool_call_id,
                content=context_content(
                    str(result_payload.get("content") or ""),
                    limit=limit,
                    metadata=result_payload.get("metadata"),
                ),
                is_error=bool(result_payload.get("is_error")),
                metadata=result_metadata,
                images=[dict(image) for image in result_payload.get("images") or []],
            )
        )
    return results


def response_from_context_payload(
    self: "AgentRuntime",
    context_payload: dict[str, Any],
) -> Response:
    context = deserialize_context(self, context_payload.get("context") or {})
    context.mark_complete()
    return Response.from_context(context)


def serialize_context(context: Context) -> dict[str, Any]:
    return {
        "system_prompt": context.system_prompt,
        "messages": [
            {
                "role": message.role.value,
                "content": message.content,
                "metadata": dict(message.metadata or {}),
            }
            for message in context.messages
        ],
        "metadata": dict(context.metadata or {}),
        "signals": dict(context.signals or {}),
        "is_complete": bool(context.is_complete),
    }


def deserialize_context(self: "AgentRuntime", payload: dict[str, Any]) -> Context:
    context = Context(
        system_prompt=payload.get("system_prompt") or self.system_prompt,
        metadata=dict(payload.get("metadata") or {}),
        signals=dict(payload.get("signals") or {}),
        is_complete=bool(payload.get("is_complete")),
    )
    for item in payload.get("messages", []):
        if not isinstance(item, dict):
            continue
        role_text = str(item.get("role") or MessageRole.USER.value)
        try:
            role = MessageRole(role_text)
        except ValueError:
            role = MessageRole.USER
        context.messages.append(
            Message(
                role=role,
                content=item.get("content", ""),
                metadata=dict(item.get("metadata") or {}),
            )
        )
    return context
