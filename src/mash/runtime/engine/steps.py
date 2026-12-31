"""The request loop's steps and the loop-state transitions they make."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import httpx

from ...core.context import Context, MessageRole, Response, ToolCall
from ...core.context import ToolResult as ContextToolResult
from ...core.llm.types import LLMContentBlock, LLMMessage, LLMRequest
from ...memory.board import entry_tokens
from ...memory.failed_turns import cancelled_turn_metadata, failed_turn_metadata
from ...logging.trace_context import (
    bound_loop_index,
    get_workflow_id,
)
from ...otel import semconv
from ...tools.sandbox import write_sandbox_file
from ...tools.refs import RefError, fill_refs, has_refs
from ...tools.worklist import WORKLIST_PROMPT
from ...tools.tool_results import SAVED_TO, result_file_path
from .. import context as context_helpers
from .. import factory as factory_helpers
from ..events import RequestStatus, RuntimeEvent, RuntimeEventType
from ..errors import EmptyResponseError
from ..events.types import EndStatus
from ..host.directory import append_context_block
from ..requests import (
    app_id_from_request_metadata,
    append_runtime_event,
    is_conversation_request,
    policy_from_request_metadata,
    policy_id_from_request_metadata,
)

if TYPE_CHECKING:
    from ..service import AgentRuntime

log = logging.getLogger(__name__)


def _merge_tool_usage(
    existing: dict[str, Any] | None,
    snapshot: dict[str, Any] | None,
) -> dict[str, dict[str, int]]:
    merged: dict[str, dict[str, int]] = {}
    for source in (existing or {}, snapshot or {}):
        for name, entry in dict(source).items():
            if not isinstance(entry, dict):
                continue
            target = merged.setdefault(str(name), {"tokens": 0, "invocations": 0})
            target["tokens"] = max(target["tokens"], int(entry.get("tokens", 0) or 0))
            target["invocations"] = max(
                target["invocations"],
                int(entry.get("invocations", 0) or 0),
            )
    return merged


def _record_tool_invocation(
    tool_usage: dict[str, Any] | None,
    tool_name: str,
) -> dict[str, dict[str, int]]:
    merged = _merge_tool_usage(tool_usage, None)
    cleaned_name = str(tool_name or "").strip()
    if not cleaned_name:
        return merged
    entry = merged.setdefault(cleaned_name, {"tokens": 0, "invocations": 0})
    entry["invocations"] += 1
    return merged


def _step_tool_result_payload(
    tool_call: ToolCall,
    result: ContextToolResult,
    *,
    duration_ms: int,
) -> dict[str, Any]:
    result_metadata = dict(result.metadata or {})
    payload: dict[str, Any] = {
        "tool_call_id": tool_call.id,
        "tool_name": tool_call.name,
        "duration_ms": int(duration_ms),
        "result": {
            "content": result.content,
            "is_error": result.is_error,
            "metadata": result_metadata,
        },
    }
    if isinstance(result.structured_output, dict):
        payload["structured_output"] = dict(result.structured_output)
    if result.images:
        payload["result"]["images"] = [dict(image) for image in result.images]
    return payload


def _tool_attributes(tool_call: ToolCall) -> dict[str, Any]:
    return {
        semconv.GEN_AI_OPERATION_NAME: semconv.OP_EXECUTE_TOOL,
        semconv.GEN_AI_TOOL_NAME: tool_call.name,
        semconv.GEN_AI_TOOL_CALL_ID: tool_call.id,
        semconv.GEN_AI_TOOL_TYPE: "function",
    }


def _tool_start_payload(tool_call: ToolCall, *, preview: str) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "arguments": dict(tool_call.arguments or {}),
        "preview": preview,
        "attributes": _tool_attributes(tool_call),
    }
    return payload


def _tool_end_payload(
    tool_call: ToolCall, result_payload: dict[str, Any]
) -> dict[str, Any]:
    """The stored ``execute_tool.end``: the result, its status, its attributes."""
    result = dict(result_payload.get("result") or {})
    is_error = bool(result.get("is_error"))
    attributes = _tool_attributes(tool_call)
    if is_error:
        attributes[semconv.ERROR_TYPE] = "tool_error"
    payload: dict[str, Any] = {
        "status": EndStatus.ERROR.value if is_error else EndStatus.OK.value,
        "duration_ms": result_payload.get("duration_ms"),
        "result": result,
        "attributes": attributes,
    }
    if "structured_output" in result_payload:
        payload["structured_output"] = result_payload["structured_output"]
    return payload


def _chat_attributes(runtime: "AgentRuntime") -> dict[str, Any]:
    llm = runtime.agent.llm
    return {
        semconv.GEN_AI_OPERATION_NAME: semconv.OP_CHAT,
        semconv.GEN_AI_PROVIDER_NAME: str(getattr(llm, "provider_name", "unknown")),
        semconv.GEN_AI_REQUEST_MODEL: str(llm.model),
    }


def _chat_end_payload(
    runtime: "AgentRuntime", action_payload: dict[str, Any]
) -> dict[str, Any]:
    """The stored ``chat.end``: the model's turn, with usage as attributes."""
    attributes = _chat_attributes(runtime)
    attributes.update(semconv.usage_attributes(action_payload.get("token_usage")))
    stop_reason = action_payload.get("stop_reason")
    if stop_reason:
        attributes[semconv.GEN_AI_RESPONSE_FINISH_REASONS] = [str(stop_reason)]
    payload = {
        key: value
        for key, value in action_payload.items()
        if key not in {"token_usage", "trace_id"}
    }
    payload["status"] = EndStatus.OK.value
    payload["attributes"] = attributes
    return payload


def _extract_tool_structured_output(
    result_payloads: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Collect tool-asserted structured_output from a batch of result payloads.

    Returns None when no tool set it, the single value when exactly one did,
    and raises RuntimeError when more than one tool in the same batch set it.
    """
    found: list[dict[str, Any]] = [
        dict(rp["structured_output"])
        for rp in result_payloads
        if isinstance(rp.get("structured_output"), dict)
    ]
    if not found:
        return None
    if len(found) > 1:
        raise RuntimeError(
            f"multiple tools in the same turn set structured_output "
            f"({len(found)} found); exactly one tool per finishing turn may assert it"
        )
    return found[0]


def _validate_tool_structured_output(
    value: dict[str, Any],
    schema: dict[str, Any],
) -> None:
    """Check that a tool-asserted structured_output dict satisfies the schema's required fields."""
    if not isinstance(value, dict):
        raise ValueError("tool structured_output must be a JSON object (dict)")
    required = schema.get("required") or []
    missing = [str(k) for k in required if k not in value]
    if missing:
        raise ValueError(
            f"tool structured_output is missing required field(s): {', '.join(missing)}"
        )


def _step_completed_payload(
    action_payload: dict[str, Any],
    *,
    duration_ms: int,
) -> dict[str, Any]:
    tool_calls = []
    for item in list(action_payload.get("tool_calls") or []):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if name:
            tool_calls.append(name)
    return {
        "status": EndStatus.OK.value,
        "action_type": action_payload.get("action_type"),
        "tool_calls": tool_calls,
        "duration_ms": int(duration_ms),
    }


def _structured_output_instruction() -> str:
    return (
        "Produce the requested structured output for the preceding completed "
        "assistant response. Preserve the answer's facts and do not add new "
        "information."
    )


async def _plan_step_payload(
    runtime: "AgentRuntime",
    *,
    context: Context,
    session_id: str,
    trace_id: str,
    app_id: str | None = None,
    policy_id: str | None = None,
    policy: dict[str, Any] | None = None,
    parent_kind: str | None = None,
) -> dict[str, Any]:
    agent = runtime.build_turn_agent(
        session_id=session_id,
        trace_id=trace_id,
        app_id=app_id,
        policy_id=policy_id,
        policy=policy,
        parent_kind=parent_kind,
    )
    plan = await agent.plan_step(context)
    action = plan.action
    return {
        "action_type": action.type.value,
        "thought_summary": action.metadata["thought_summary"],
        "assistant_text": action.metadata.get("assistant_text"),
        "assistant_blocks": list(action.metadata.get("assistant_blocks") or []),
        "stop_reason": action.metadata.get("stop_reason"),
        "finish_status": action.metadata.get("finish_status"),
        "phase": action.metadata.get("phase"),
        "tool_calls": [
            {
                "id": tool_call.id,
                "name": tool_call.name,
                "arguments": dict(tool_call.arguments or {}),
                "parallel_safe": agent._is_parallel_safe(tool_call),
            }
            for tool_call in action.tool_calls
        ],
        "token_usage": dict(plan.token_usage or {}),
        # The context this call read and wrote: the turn compacts on it. On
        # chat.end beside the usage attributes, since providers differ in
        # whether input tokens count cached input.
        "context_tokens": _context_size(plan.token_usage),
        "tool_usage": dict(plan.tool_usage or {}),
        "duration_ms": int(plan.duration_ms),
        "trace_id": plan.trace_id or trace_id,
        "context": context_helpers.serialize_context(context),
    }


async def _run_tool_call_payload(
    runtime: "AgentRuntime",
    *,
    tool_call: ToolCall,
    session_id: str,
    trace_id: str,
    app_id: str | None = None,
    policy_id: str | None = None,
    policy: dict[str, Any] | None = None,
    parent_kind: str | None = None,
) -> tuple[ContextToolResult, int]:
    agent = runtime.build_turn_agent(
        session_id=session_id,
        trace_id=trace_id,
        app_id=app_id,
        policy_id=policy_id,
        policy=policy,
        parent_kind=parent_kind,
    )
    started_at = time.time()
    result = await agent.execute_step_tool_call(tool_call)
    return result, int((time.time() - started_at) * 1000)


def _commit_step_payload(
    runtime: "AgentRuntime",
    *,
    context: Context,
    action_payload: dict[str, Any],
    result_payloads: list[dict[str, Any]],
    step_index: int,
    tool_usage: dict[str, Any] | None,
) -> dict[str, Any]:
    action = context_helpers.action_from_payload(action_payload)
    results = context_helpers.result_payloads_to_context_results(
        result_payloads,
        limit=runtime.agent.config.tool_result_context_chars,
    )
    commit = runtime.agent.commit_step(
        context,
        action,
        results,
        step_index=step_index,
        tool_usage=tool_usage,
    )
    return {
        "context": context_helpers.serialize_context(commit.context),
        "done": bool(commit.done),
        "signals": dict(commit.signals or {}),
    }


def _context_size(token_usage: dict[str, Any] | None) -> int:
    """A call's context size: the provider's count, or input plus output."""
    usage = dict(token_usage or {})
    if usage.get("context") is not None:
        return int(usage["context"])
    return int(usage.get("input", 0) or 0) + int(usage.get("output", 0) or 0)


def _int_or_zero(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


async def _persist_turn_payload(
    runtime: "AgentRuntime",
    *,
    message: str,
    session_id: str,
    response: Response,
    signals: dict[str, Any],
    context_tokens: int,
    extra_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    response_metadata = dict(response.metadata or {})
    token_usage = response_metadata.get("token_usage") or {}
    response_metadata["token_usage"] = token_usage
    if extra_metadata:
        response_metadata.update(dict(extra_metadata))
    trace_id = response_metadata.get("trace_id")
    resolved_trace_id = str(trace_id or uuid.uuid4())
    # A workflow task's turn carries its workflow_id/run_id/task_id. Saving
    # the turn again (a recovered request) stores nothing new.
    workflow_id = response_metadata.get("workflow_id") or None
    workflow_run_id = response_metadata.get("workflow_run_id") or None
    task_id = response_metadata.get("task_id") or None
    await runtime.store.append_entry(
        app_id=app_id_from_request_metadata(response_metadata),
        trace_id=resolved_trace_id,
        session_id=session_id,
        agent_id=runtime.agent_id,
        user_message=message,
        agent_response=response.text,
        signals=signals,
        context_tokens=int(context_tokens),
        tokens=entry_tokens(
            agent_id=runtime.agent_id,
            user_message=message,
            agent_response=response.text,
            metadata=response_metadata,
        ),
        metadata=response_metadata,
        workflow_id=workflow_id,
        workflow_run_id=workflow_run_id,
        task_id=task_id,
    )
    response_payload = {
        "text": response.text,
        "signals": dict(signals or {}),
        "metadata": dict(response_metadata or {}),
    }
    if response.assistant_blocks:
        response_payload["assistant_blocks"] = list(response.assistant_blocks)
    if "structured_output" in response_metadata:
        response_payload["structured_output"] = response_metadata["structured_output"]
    return {
        "trace_id": resolved_trace_id,
        "response": response_payload,
        "context_tokens": int(context_tokens),
        "signals": dict(signals or {}),
        "response_metadata": dict(response_metadata or {}),
    }


async def start_request_trace(
    runtime: "AgentRuntime",
    request_id: str,
    session_id: str,
    message: str,
) -> str:
    """Open the request's context load and return its trace id.

    The trace id was minted on ``invoke_agent.start`` when the request was
    accepted; reading it from that row gives a replay the same id.
    """
    del message
    events = await runtime.runtime_store.list_request_events(request_id)
    accepted_trace_id = next(
        (
            event.trace_id
            for event in events
            if event.event_type == RuntimeEventType.INVOKE_AGENT_START.value
            and event.trace_id
        ),
        None,
    )
    # workflow_id / workflow_run_id are stamped by append_runtime_event from the
    # bound workflow context when the request was issued by a workflow task.
    started = await append_runtime_event(
        runtime,
        RuntimeEvent(
            request_id=request_id,
            agent_id=runtime.agent_id,
            trace_id=accepted_trace_id or str(uuid.uuid4()),
            session_id=session_id,
            event_type=RuntimeEventType.CONTEXT_LOAD_START.value,
            dedupe_key="request.started",
            payload={},
        ),
    )
    return str(started.trace_id)


def initial_state(
    *,
    context: dict[str, Any],
    request_metadata: dict[str, Any] | None,
) -> dict[str, Any]:
    """The loop state before the first step, from the loaded context.

    The app, policy and parent come from the request metadata stored on
    ``invoke_agent.start``, so a recovered request keeps them.
    """
    metadata = dict(request_metadata or {})
    parent = metadata.get("parent")
    return {
        "context": dict(context or {}),
        "app_id": app_id_from_request_metadata(metadata),
        "policy_id": policy_id_from_request_metadata(metadata),
        "policy": policy_from_request_metadata(metadata),
        "parent_kind": parent.get("kind") if isinstance(parent, dict) else None,
        "loop_index": 0,
        "aggregate_usage": {"input": 0, "output": 0},
        "tool_usage": {},
        "action": None,
        "result_payloads": [],
        "signals": {},
        "done": False,
    }


async def load_request_context(
    runtime: "AgentRuntime",
    request_id: str,
    session_id: str,
    trace_id: str,
    message: str,
    request_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Load the request's context and record it on ``mash.context_load.end``.

    The event holds what a recovered request needs to build the same context:
    the system prompt as rendered now (the Cortex profile changes over time),
    and for a request the companion routed the board position it read
    (``board.up_to``).
    """
    metadata = dict(request_metadata or {})
    app_id = app_id_from_request_metadata(metadata)
    system_prompt = runtime.system_prompt
    if factory_helpers.request_sandbox(runtime, policy_from_request_metadata(metadata)):
        # The request gets the worklist tools (``build_turn_agent``).
        system_prompt = append_context_block(system_prompt, WORKLIST_PROMPT)
    # The caller's per-request context goes after the agent's own prompt.
    system_prompt = append_context_block(system_prompt, metadata.get("context"))
    cortex = runtime.get_cortex()
    if cortex is not None and app_id:
        system_prompt = append_context_block(
            system_prompt, await cortex.profile_block(app_id)
        )
    context_payload = await context_helpers.build_context_payload(
        runtime,
        session_id=session_id,
        message=message,
        system_prompt=system_prompt,
        conversation=is_conversation_request(metadata),
        request_metadata=metadata,
    )
    loaded: dict[str, Any] = {"status": EndStatus.OK.value, "system_prompt": system_prompt}
    if "board" in context_payload:
        loaded["board"] = dict(context_payload["board"])
    await append_runtime_event(
        runtime,
        RuntimeEvent(
            request_id=request_id,
            agent_id=runtime.agent_id,
            trace_id=trace_id,
            session_id=session_id,
            event_type=RuntimeEventType.CONTEXT_LOAD_END.value,
            dedupe_key="context.loaded",
            payload=loaded,
        ),
    )
    return initial_state(
        context=dict(context_payload.get("context") or {}),
        request_metadata=metadata,
    )


async def plan_request_step(
    runtime: "AgentRuntime",
    request_id: str,
    session_id: str,
    trace_id: str,
    workflow_state: dict[str, Any],
) -> dict[str, Any]:
    loop_index = int(workflow_state.get("loop_index") or 0)
    # A step spans think, act and commit, so its clock starts before the LLM call.
    step_started_at = float(time.time())
    await append_runtime_event(
        runtime,
        RuntimeEvent(
            request_id=request_id,
            agent_id=runtime.agent_id,
            trace_id=trace_id,
            session_id=session_id,
            loop_index=loop_index,
            step_key=f"chat.start.{loop_index}",
            event_type=RuntimeEventType.CHAT_START.value,
            dedupe_key=f"llm.think.started.{loop_index}",
            payload={"attributes": _chat_attributes(runtime)},
        ),
    )
    # A final step with no text is retried once, from the state's context,
    # since the failed attempt added its empty message to the one it read.
    for attempt in (1, 2):
        context = context_helpers.deserialize_context(
            runtime, workflow_state.get("context") or {}
        )
        # Bound for the model call, so its chat.delta rows key by this step.
        with bound_loop_index(loop_index):
            plan_payload = await _plan_step_payload(
                runtime,
                context=context,
                session_id=session_id,
                trace_id=trace_id,
                app_id=workflow_state.get("app_id"),
                policy_id=workflow_state.get("policy_id"),
                policy=workflow_state.get("policy"),
                parent_kind=workflow_state.get("parent_kind"),
            )
        if not _is_empty_final(plan_payload):
            break
        detail = (
            f"stop_reason={plan_payload.get('stop_reason')}, "
            f"finish_status={plan_payload.get('finish_status')}"
        )
        if attempt == 2:
            raise EmptyResponseError(
                f"The model returned no answer twice ({detail})."
            )
        log.warning(
            "request %s step %d: the model returned no answer (%s); retrying once",
            request_id,
            loop_index,
            detail,
        )
    action_payload = {
        key: value
        for key, value in dict(plan_payload or {}).items()
        if key != "context"
    }
    # Filled in before chat.end, so the approval, execute_tool.start and a
    # recovered request all see the values. The assistant blocks keep the
    # reference: the model's context never holds the values twice.
    action_payload = await _fill_action_refs(
        runtime, action_payload, policy=workflow_state.get("policy")
    )
    action_payload = _with_previews(runtime, action_payload)
    await append_runtime_event(
        runtime,
        RuntimeEvent(
            request_id=request_id,
            agent_id=runtime.agent_id,
            trace_id=trace_id,
            session_id=session_id,
            loop_index=loop_index,
            step_key=f"chat.end.{loop_index}",
            event_type=RuntimeEventType.CHAT_END.value,
            dedupe_key=f"llm.think.{loop_index}",
            payload=_chat_end_payload(runtime, action_payload),
        ),
    )
    return apply_plan(
        runtime,
        workflow_state,
        with_approval(runtime, action_payload),
        step_started_at=step_started_at,
    )


async def _fill_action_refs(
    runtime: "AgentRuntime",
    action_payload: dict[str, Any],
    *,
    policy: dict[str, Any] | None,
) -> dict[str, Any]:
    """The action with each tool call's references (``refs.py``) filled in.

    A reference that cannot be filled stays as it is; running the call tries
    again and returns the error to the model (``_execute_and_record_tool_call``).
    """
    calls = list(action_payload.get("tool_calls") or [])
    if not any(has_refs((call or {}).get("arguments")) for call in calls):
        return action_payload
    sandbox = factory_helpers.request_sandbox(runtime, policy)
    if sandbox is None:
        return action_payload
    host_api_url, token = sandbox
    filled = []
    for call in calls:
        arguments = (call or {}).get("arguments")
        if has_refs(arguments):
            try:
                call = {
                    **call,
                    "arguments": await fill_refs(
                        host_api_url=host_api_url, token=token, arguments=arguments
                    ),
                }
            except RefError as exc:
                log.info("could not fill a reference of %s: %s", call.get("id"), exc)
        filled.append(call)
    return {**action_payload, "tool_calls": filled}


def _is_empty_final(plan_payload: dict[str, Any]) -> bool:
    """A final step with no text: no tool call and no answer, whatever the stop reason."""
    return not plan_payload.get("tool_calls") and not str(
        plan_payload.get("assistant_text") or ""
    ).strip()


def _with_previews(runtime: "AgentRuntime", action_payload: dict[str, Any]) -> dict[str, Any]:
    """The action with each tool call's one line (``tools/preview.py``) as
    ``preview``, from its filled-in arguments."""
    calls = action_payload.get("tool_calls")
    if not calls:
        return action_payload
    return {
        **action_payload,
        "tool_calls": [
            {
                **call,
                "preview": runtime.agent.tools.preview(
                    str(call.get("name") or ""), dict(call.get("arguments") or {})
                ),
            }
            if isinstance(call, dict)
            else call
            for call in calls
        ],
    }


def with_approval(runtime: "AgentRuntime", action_payload: dict[str, Any]) -> dict[str, Any]:
    """The action with its approval interaction, when a call needs one.

    The prompt names each call by its preview, and ``tool_calls`` lists the
    calls asked about, so a client can show them or their full arguments.
    """
    calls = [tc for tc in list(action_payload.get("tool_calls") or []) if isinstance(tc, dict)]
    needs_approval = set(
        runtime.agent.tools.tools_requiring_approval([str(tc.get("name") or "") for tc in calls])
    )
    asked = [tc for tc in calls if str(tc.get("name") or "") in needs_approval]
    if not asked:
        return action_payload
    lines = [
        str(tc.get("preview") or "")
        or runtime.agent.tools.preview(str(tc.get("name") or ""), tc.get("arguments") or {})
        for tc in asked
    ]
    prompt = (
        f"Approve {lines[0]}?"
        if len(lines) == 1
        else "Approve these calls?\n" + "\n".join(f"- {line}" for line in lines)
    )
    return {
        **action_payload,
        "interaction": {
            "type": "approval",
            "prompt": prompt,
            "tool_calls": [
                {"id": str(tc.get("id") or ""), "name": str(tc.get("name") or ""), "preview": line}
                for tc, line in zip(asked, lines)
            ],
            "timeout_seconds": 300,
        },
    }


def apply_plan(
    runtime: "AgentRuntime",
    workflow_state: dict[str, Any],
    action_payload: dict[str, Any],
    *,
    step_started_at: float,
) -> dict[str, Any]:
    """The loop state after a model call: its assistant message and usage.

    The running loop and the rebuild from ``chat.end`` both use it, so a
    recovered request holds the context the running one held. It adds what
    ``Agent._parse_response_to_action`` adds to the context: the assistant
    blocks, and the truncation marks of a text answer cut at max_tokens.
    """
    context = context_helpers.deserialize_context(
        runtime, workflow_state.get("context") or {}
    )
    blocks = list(action_payload.get("assistant_blocks") or [])
    if blocks:
        phase = action_payload.get("phase")
        context.add_message(
            MessageRole.ASSISTANT, blocks, **({"phase": phase} if phase else {})
        )
    if not action_payload.get("tool_calls") and action_payload.get("stop_reason") == "max_tokens":
        context.metadata["truncated"] = True
        context.metadata["stop_reason"] = "max_tokens"

    aggregate_usage = dict(workflow_state.get("aggregate_usage") or {})
    token_usage = dict(action_payload.get("token_usage") or {})
    aggregate_usage["input"] = int(aggregate_usage.get("input", 0) or 0) + int(
        token_usage.get("input", 0) or 0
    )
    aggregate_usage["output"] = int(aggregate_usage.get("output", 0) or 0) + int(
        token_usage.get("output", 0) or 0
    )
    return {
        **dict(workflow_state or {}),
        "context": context_helpers.serialize_context(context),
        "aggregate_usage": aggregate_usage,
        # The context as the model last read it: the turn compacts on this.
        "context_tokens": int(
            action_payload["context_tokens"]
            if action_payload.get("context_tokens") is not None
            else _context_size(token_usage)
        ),
        "tool_usage": _merge_tool_usage(
            workflow_state.get("tool_usage"),
            action_payload.get("tool_usage"),
        ),
        "action": action_payload,
        "result_payloads": [],
        "signals": {},
        "done": False,
        "step_started_at": step_started_at,
    }


def counts_as_invocation(result_payload: dict[str, Any]) -> bool:
    """Whether a call was invoked, for the tool-usage signals: a call the user
    denied was not; every other call was, the ones the loop answers itself
    (AskUser, browser_handoff) included."""
    metadata = (result_payload.get("result") or {}).get("metadata") or {}
    return not (isinstance(metadata, dict) and metadata.get("denied"))


def record_invocation(
    workflow_state: dict[str, Any], result_payload: dict[str, Any]
) -> dict[str, Any]:
    """The state with the call counted in ``tool_usage`` when it was invoked."""
    if not counts_as_invocation(result_payload):
        return workflow_state
    return {
        **workflow_state,
        "tool_usage": _record_tool_invocation(
            workflow_state.get("tool_usage"), str(result_payload.get("tool_name") or "")
        ),
    }


async def record_tool_start(
    runtime: "AgentRuntime",
    *,
    request_id: str,
    session_id: str,
    trace_id: str,
    loop_index: int,
    tool_call: ToolCall,
) -> None:
    """Append the call's ``execute_tool.start``; a repeat is a no-op."""
    await append_runtime_event(
        runtime,
        RuntimeEvent(
            request_id=request_id,
            agent_id=runtime.agent_id,
            trace_id=trace_id,
            session_id=session_id,
            loop_index=loop_index,
            step_key=f"execute_tool.start.{loop_index}.{tool_call.id}",
            event_type=RuntimeEventType.EXECUTE_TOOL_START.value,
            dedupe_key=f"tool.call.started.{loop_index}.{tool_call.id}",
            payload=_tool_start_payload(
                tool_call,
                preview=runtime.agent.tools.preview(tool_call.name, tool_call.arguments),
            ),
        ),
    )


async def record_tool_end(
    runtime: "AgentRuntime",
    *,
    request_id: str,
    session_id: str,
    trace_id: str,
    loop_index: int,
    tool_call: ToolCall,
    result_payload: dict[str, Any],
) -> None:
    """Append the call's ``execute_tool.end``: every result the loop uses has one,
    so a recovered request finds it there."""
    await append_runtime_event(
        runtime,
        RuntimeEvent(
            request_id=request_id,
            agent_id=runtime.agent_id,
            trace_id=trace_id,
            session_id=session_id,
            loop_index=loop_index,
            step_key=f"execute_tool.end.{loop_index}.{tool_call.id}",
            event_type=RuntimeEventType.EXECUTE_TOOL_END.value,
            dedupe_key=f"tool.call.{loop_index}.{tool_call.id}",
            payload=_tool_end_payload(tool_call, result_payload),
        ),
    )


async def _execute_and_record_tool_call(
    runtime: "AgentRuntime",
    *,
    request_id: str,
    session_id: str,
    trace_id: str,
    loop_index: int,
    tool_call: ToolCall,
    app_id: str | None = None,
    policy_id: str | None = None,
    policy: dict[str, Any] | None = None,
    parent_kind: str | None = None,
) -> dict[str, Any]:
    """Run one tool call, emitting its started/completed events.

    Returns the result payload. This is the shared body for both the single
    serial step and the parallel batch step, so event keys and result shape are
    identical no matter which path executed the call.
    """
    ids = {
        "request_id": request_id,
        "session_id": session_id,
        "trace_id": trace_id,
        "loop_index": loop_index,
        "tool_call": tool_call,
    }
    unfilled = await _fill_call_refs(runtime, tool_call, policy=policy)
    if isinstance(unfilled, ToolCall):
        tool_call = ids["tool_call"] = unfilled
        unfilled = None
    await record_tool_start(runtime, **ids)
    if unfilled is not None:
        result, duration_ms = unfilled, 0
    else:
        result, duration_ms = await _run_tool_call_payload(
            runtime,
            tool_call=tool_call,
            session_id=session_id,
            trace_id=trace_id,
            app_id=app_id,
            policy_id=policy_id,
            policy=policy,
            parent_kind=parent_kind,
        )
    result_payload = _step_tool_result_payload(
        tool_call,
        result,
        duration_ms=duration_ms,
    )
    await _save_long_result(
        runtime,
        request_id=request_id,
        trace_id=trace_id,
        tool_call=tool_call,
        result_payload=result_payload,
        policy=policy,
    )
    await record_tool_end(runtime, **ids, result_payload=result_payload)
    return result_payload


async def _fill_call_refs(
    runtime: "AgentRuntime", tool_call: ToolCall, *, policy: dict[str, Any] | None
) -> ToolCall | ContextToolResult | None:
    """A call still holding references (``refs.py``), filled in; or the error
    the model gets when they cannot be; None when the call holds none."""
    if not has_refs(tool_call.arguments):
        return None
    sandbox = factory_helpers.request_sandbox(runtime, policy)
    if sandbox is None:
        return ContextToolResult(
            tool_call_id=tool_call.id,
            content="$worklist and $file references need a sandbox, and this request has none",
            is_error=True,
        )
    host_api_url, token = sandbox
    try:
        arguments = await fill_refs(
            host_api_url=host_api_url, token=token, arguments=tool_call.arguments
        )
    except RefError as exc:
        return ContextToolResult(tool_call_id=tool_call.id, content=str(exc), is_error=True)
    return ToolCall(id=tool_call.id, name=tool_call.name, arguments=arguments)


async def _save_long_result(
    runtime: "AgentRuntime",
    *,
    request_id: str,
    trace_id: str,
    tool_call: ToolCall,
    result_payload: dict[str, Any],
    policy: dict[str, Any] | None,
) -> None:
    """Save a result too long for the context to the request's sandbox.

    The file's path goes in the result's metadata as ``saved_to``, and the
    model sees a note naming it (``context_content``). Without a sandbox, or
    when the write fails, the result stays as it is and the model gets all of
    it.
    """
    result = result_payload["result"]
    content = str(result.get("content") or "")
    if len(content) <= runtime.agent.config.tool_result_context_chars:
        return
    sandbox = factory_helpers.request_sandbox(runtime, policy)
    if sandbox is None:
        return
    host_api_url, token = sandbox
    path = result_file_path(trace_id, tool_call.id)
    try:
        await write_sandbox_file(
            host_api_url=host_api_url,
            token=token,
            request_id=request_id,
            path=path,
            data=content.encode("utf-8"),
        )
    except Exception as exc:
        log.warning("could not save the result of %s to the sandbox: %s", tool_call.id, exc)
        return
    result["metadata"] = {**dict(result.get("metadata") or {}), SAVED_TO: path}


def _tool_call_from_payload(tool_call_payload: dict[str, Any]) -> ToolCall:
    return ToolCall(
        id=str(tool_call_payload.get("id") or ""),
        name=str(tool_call_payload.get("name") or ""),
        arguments=dict(tool_call_payload.get("arguments") or {}),
    )


async def run_step_tool_call(
    runtime: "AgentRuntime",
    request_id: str,
    session_id: str,
    trace_id: str,
    workflow_state: dict[str, Any],
    tool_call_payload: dict[str, Any],
) -> dict[str, Any]:
    loop_index = int(workflow_state.get("loop_index") or 0)
    tool_call = _tool_call_from_payload(tool_call_payload)
    result_payload = await _execute_and_record_tool_call(
        runtime,
        request_id=request_id,
        session_id=session_id,
        trace_id=trace_id,
        loop_index=loop_index,
        tool_call=tool_call,
        app_id=workflow_state.get("app_id"),
        policy_id=workflow_state.get("policy_id"),
        policy=workflow_state.get("policy"),
        parent_kind=workflow_state.get("parent_kind"),
    )
    return {
        **dict(workflow_state or {}),
        "result_payloads": list(workflow_state.get("result_payloads") or [])
        + [result_payload],
        "tool_usage": _record_tool_invocation(
            workflow_state.get("tool_usage"),
            tool_call.name,
        ),
    }


async def _run_bounded(
    limit: int,
    count: int,
    start: Callable[[int], Awaitable[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Run *count* awaitables, at most *limit* at a time, in index order.

    A fixed pool of workers pulls indices off one shared iterator, so the
    number of live tasks is ``min(limit, count)`` rather than ``count``.
    ``asyncio.gather`` over every call would instead schedule them all at once
    and leave the rest parked on a semaphore, making pending-task count scale
    with the batch instead of with the configured cap.

    Advancing the shared iterator is safe without a lock: ``next`` runs no
    ``await``, and coroutines on one event loop only interleave at await
    points, so no two workers can take the same index.
    """
    results: list[dict[str, Any]] = [{} for _ in range(count)]
    indices = iter(range(count))

    async def _worker() -> None:
        for index in indices:
            results[index] = await start(index)

    await asyncio.gather(*(_worker() for _ in range(min(limit, count))))
    return results


async def run_step_tool_batch(
    runtime: "AgentRuntime",
    request_id: str,
    session_id: str,
    trace_id: str,
    workflow_state: dict[str, Any],
    tool_call_payloads: list[dict[str, Any]],
) -> dict[str, Any]:
    """Execute a batch of parallel-safe tool calls concurrently.

    The loop checkpoints the batch's results together, so crash recovery
    either has all of them or re-runs the whole batch. Each call
    still builds its own turn agent (mirroring the serial path), so concurrent
    executions share no mutable agent state. Concurrency is capped by the
    agent's ``max_parallel_tools`` so a wide fan-out can't exhaust the
    connection pool or downstream limits. Results are appended in call order so
    they map back to their ``tool_call_id``.

    The cap bounds admission, not just execution: a fixed pool of at most
    ``max_parallel_tools`` workers drains the calls, so a wide batch costs a
    fixed number of pending tasks rather than one per call.
    """
    loop_index = int(workflow_state.get("loop_index") or 0)
    app_id = workflow_state.get("app_id")
    policy_id = workflow_state.get("policy_id")
    policy = workflow_state.get("policy")
    parent_kind = workflow_state.get("parent_kind")
    tool_calls = [_tool_call_from_payload(p) for p in tool_call_payloads]

    max_parallel = max(1, int(runtime.agent.config.max_parallel_tools))
    async def _run_one(index: int) -> dict[str, Any]:
        return await _execute_and_record_tool_call(
            runtime,
            request_id=request_id,
            session_id=session_id,
            trace_id=trace_id,
            loop_index=loop_index,
            tool_call=tool_calls[index],
            app_id=app_id,
            policy_id=policy_id,
            policy=policy,
            parent_kind=parent_kind,
        )

    result_payloads = await _run_bounded(max_parallel, len(tool_calls), _run_one)

    tool_usage = workflow_state.get("tool_usage")
    for tool_call in tool_calls:
        tool_usage = _record_tool_invocation(tool_usage, tool_call.name)

    return {
        **dict(workflow_state or {}),
        "result_payloads": list(workflow_state.get("result_payloads") or [])
        + list(result_payloads),
        "tool_usage": tool_usage,
    }


def commit_state(
    runtime: "AgentRuntime",
    workflow_state: dict[str, Any],
    structured_output_request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The loop state after a step's commit: its results observed into the context.

    Pure: the running loop and the rebuild from the event log both use it.
    Raises ``MaxStepsExhaustedError`` when the agent wants another step and
    has none left.
    """
    loop_index = int(workflow_state.get("loop_index") or 0)
    context = context_helpers.deserialize_context(
        runtime, workflow_state.get("context") or {}
    )
    action_payload = dict(workflow_state.get("action") or {})
    result_payloads = list(workflow_state.get("result_payloads") or [])
    commit_payload = _commit_step_payload(
        runtime,
        context=context,
        action_payload=action_payload,
        result_payloads=result_payloads,
        step_index=loop_index,
        tool_usage=dict(workflow_state.get("tool_usage") or {}),
    )
    done = bool(commit_payload.get("done"))
    updated: dict[str, Any] = {
        **dict(workflow_state or {}),
        "context": dict(commit_payload.get("context") or {}),
        "loop_index": loop_index if done else loop_index + 1,
        "signals": dict(commit_payload.get("signals") or {}),
        "action": None,
        "result_payloads": [],
        "done": done,
        "step_started_at": None,
    }
    # The answer belongs to this step's action: the next step's approval is
    # its own question.
    updated.pop("interaction_response", None)
    if done and isinstance(structured_output_request, dict):
        tool_so = _extract_tool_structured_output(result_payloads)
        if tool_so is not None:
            _validate_tool_structured_output(tool_so, structured_output_request)
            updated["structured_output"] = tool_so
    return updated


async def commit_request_step(
    runtime: "AgentRuntime",
    request_id: str,
    session_id: str,
    trace_id: str,
    workflow_state: dict[str, Any],
    structured_output_request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    loop_index = int(workflow_state.get("loop_index") or 0)
    action_payload = dict(workflow_state.get("action") or {})
    updated = commit_state(runtime, workflow_state, structured_output_request)
    step_started_at = workflow_state.get("step_started_at")
    if step_started_at is None:
        step_duration_ms = 0
    else:
        try:
            step_duration_ms = max(
                0, int((time.time() - float(step_started_at)) * 1000)
            )
        except (TypeError, ValueError):
            step_duration_ms = 0
    await append_runtime_event(
        runtime,
        RuntimeEvent(
            request_id=request_id,
            agent_id=runtime.agent_id,
            trace_id=trace_id,
            session_id=session_id,
            loop_index=loop_index,
            step_key=f"mash.step.end.{loop_index}",
            event_type=RuntimeEventType.STEP_END.value,
            dedupe_key=f"step.completed.{loop_index}",
            payload={
                **_step_completed_payload(action_payload, duration_ms=step_duration_ms),
                "attributes": {semconv.MASH_LOOP_INDEX: loop_index},
            },
        ),
    )
    return updated


async def persist_completed_turn(
    runtime: "AgentRuntime",
    request_id: str,
    session_id: str,
    trace_id: str,
    message: str,
    workflow_state: dict[str, Any],
    request_metadata: dict[str, Any],
) -> dict[str, Any]:
    response = context_helpers.response_from_context_payload(
        runtime,
        {"context": dict(workflow_state.get("context") or {})},
    )
    response.metadata["trace_id"] = trace_id
    response.metadata["token_usage"] = dict(workflow_state.get("aggregate_usage") or {})
    structured_output = workflow_state.get("structured_output")
    if structured_output is not None:
        response.metadata["structured_output"] = structured_output
    turn_payload = await _persist_turn_payload(
        runtime,
        message=message,
        session_id=session_id,
        response=response,
        signals=dict(workflow_state.get("signals") or {}),
        context_tokens=int(workflow_state.get("context_tokens") or 0),
        extra_metadata=request_metadata,
    )
    return turn_payload


async def persist_failed_turn(
    runtime: "AgentRuntime",
    session_id: str,
    trace_id: str | None,
    message: str,
    error_payload: dict[str, Any],
    request_metadata: dict[str, Any],
) -> None:
    """Save a failed request's user message as a turn with no reply.

    Replay shows the message and the error before the next user message, so
    "try again" refers to this request.
    """
    await _persist_unanswered_turn(
        runtime,
        session_id,
        trace_id,
        message,
        failed_turn_metadata(error_payload),
        request_metadata,
    )


async def persist_cancelled_turn(
    runtime: "AgentRuntime",
    session_id: str,
    trace_id: str | None,
    message: str,
    request_metadata: dict[str, Any],
) -> None:
    """Save a cancelled request's user message as a turn with no reply.

    Replay shows it before the next user message, as stopped by the user.
    """
    await _persist_unanswered_turn(
        runtime, session_id, trace_id, message, cancelled_turn_metadata(), request_metadata
    )


async def _persist_unanswered_turn(
    runtime: "AgentRuntime",
    session_id: str,
    trace_id: str | None,
    message: str,
    marker: dict[str, Any],
    request_metadata: dict[str, Any],
) -> None:
    """Save the message with no reply, marked by ``marker``, unless the
    request's turn is saved already.

    It carries over the latest turn's context size, since the request leaves
    the session's context as it was.
    """
    resolved_trace_id = str(trace_id or uuid.uuid4())
    latest_turns = await runtime.store.get_turns(
        session_id=session_id, agent_id=runtime.agent_id, limit=1
    )
    latest_turn = latest_turns[-1] if latest_turns else None
    if latest_turn is not None and str(latest_turn.get("trace_id")) == resolved_trace_id:
        # The request ended after its turn was saved.
        return
    metadata = dict(request_metadata or {})
    metadata.update(marker)
    metadata["trace_id"] = resolved_trace_id
    metadata["token_usage"] = {}
    await runtime.store.append_entry(
        app_id=app_id_from_request_metadata(metadata),
        trace_id=resolved_trace_id,
        session_id=session_id,
        agent_id=runtime.agent_id,
        user_message=message,
        agent_response="",
        signals={},
        # The session's context is still the size its latest turn left it.
        context_tokens=(
            _int_or_zero(latest_turn.get("context_tokens"))
            if latest_turn is not None
            else 0
        ),
        tokens=entry_tokens(
            agent_id=runtime.agent_id,
            user_message=message,
            agent_response="",
            metadata=metadata,
        ),
        metadata=metadata,
    )


async def finalize_structured_output(
    runtime: "AgentRuntime",
    request_id: str,
    session_id: str,
    trace_id: str,
    workflow_state: dict[str, Any],
    structured_output_request: dict[str, Any],
) -> dict[str, Any]:
    # The loop binds the request's session and trace in context, where the
    # provider reads them for the call's events.
    del request_id, session_id, trace_id
    context = context_helpers.deserialize_context(
        runtime,
        workflow_state.get("context") or {},
    )
    final_text = Response.from_context(context).text
    if not final_text:
        raise RuntimeError("no assistant response found to finalize structured output")
    prompt = f"The agent produced the following response:\n\n{final_text}\n\n{_structured_output_instruction()}"
    messages = [LLMMessage(role="user", content=[LLMContentBlock.text(prompt)])]
    llm_request = LLMRequest(
        model=runtime.agent.llm.model,
        system=context.system_prompt,
        messages=messages,
        tools=[],
        max_tokens=runtime.agent.config.max_tokens,
        temperature=runtime.agent.config.temperature,
        provider_options={
            **runtime.agent.config.provider_options,
            "structured_output": dict(structured_output_request),
        },
    )
    response = await runtime.agent.llm.send(llm_request)
    if response.stop_reason in {"max_tokens", "refusal", "error"}:
        raise RuntimeError(
            f"structured output finalizer failed with stop reason: {response.stop_reason}"
        )
    try:
        decoded = json.loads(response.text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"structured output finalizer returned invalid JSON: {exc.msg}"
        ) from exc
    if not isinstance(decoded, dict):
        raise RuntimeError("structured output finalizer must return a JSON object")

    aggregate_usage = dict(workflow_state.get("aggregate_usage") or {})
    if response.usage is not None:
        input_tokens = response.usage.input_tokens
        output_tokens = response.usage.output_tokens
        if input_tokens is not None:
            aggregate_usage["input"] = int(aggregate_usage.get("input", 0) or 0) + int(
                input_tokens
            )
        if output_tokens is not None:
            aggregate_usage["output"] = int(aggregate_usage.get("output", 0) or 0) + int(
                output_tokens
            )

    return {
        **dict(workflow_state or {}),
        "aggregate_usage": aggregate_usage,
        "structured_output": dict(decoded),
    }


INTERACTION_SCHEMAS = {
    "approval": {"type": "enum", "options": ["approve", "deny", "skip"]},
    "info": {"type": "text"},
    "choice": lambda options: {"type": "multi_select", "options": list(options)},
    # A browser handoff: the user acts in a live view, then says how it went.
    "browser": {"type": "enum", "options": ["done", "cancel"]},
}


def interaction_response_error(schema: Any, response: Any) -> str | None:
    """Why ``response`` does not answer an interaction of ``schema``, or None."""
    kind = schema.get("type") if isinstance(schema, dict) else "text"
    options = list(schema.get("options") or []) if isinstance(schema, dict) else []
    if kind == "enum":
        if not isinstance(response, str) or response not in options:
            return f"response must be one of {options}"
    elif kind == "multi_select":
        if not isinstance(response, list) or not all(
            isinstance(item, str) and item in options for item in response
        ):
            return f"response must be a list of options from {options}"
    elif not isinstance(response, str):
        return "response must be a string"
    return None


# Interaction ids are UUID5s in this namespace, derived from a key that names
# the interaction's place in a request, so a recovered request arrives at the
# same id.
INTERACTION_NAMESPACE = uuid.UUID("3c9a6f52-1d7e-4b8a-9f0c-5e2d8b4a7c16")


def derive_interaction_id(key: str) -> str:
    """The interaction id for ``key``: the same key always gives the same id."""
    return f"itr_{uuid.uuid5(INTERACTION_NAMESPACE, key).hex[:12]}"


def interaction_schema(interaction_type: str, options: list[str] | None = None) -> dict[str, Any]:
    """The answer schema of an interaction of ``interaction_type``."""
    if interaction_type == "choice":
        return INTERACTION_SCHEMAS["choice"](options or [])
    return dict(INTERACTION_SCHEMAS.get(interaction_type, {"type": "text"}))


async def emit_interaction_create(
    runtime: "AgentRuntime",
    request_id: str,
    session_id: str,
    trace_id: str,
    *,
    interaction_id: str,
    interaction_type: str,
    prompt: str,
    schema: dict[str, Any],
    timeout_seconds: int | None,
    extra: dict[str, Any] | None = None,
) -> RuntimeEvent:
    """Append the interaction's create event; a repeat with the same id is a no-op."""
    return await append_runtime_event(
        runtime,
        RuntimeEvent(
            request_id=request_id,
            agent_id=runtime.agent_id,
            trace_id=trace_id,
            session_id=session_id,
            event_type=RuntimeEventType.INTERACTION_START.value,
            dedupe_key=f"interaction.create.{interaction_id}",
            payload={
                # Type-specific fields: a browser handoff's url and expires_at, an
                # approval's tool_calls (id, name, preview).
                **dict(extra or {}),
                "interaction_id": interaction_id,
                "type": interaction_type,
                "prompt": prompt,
                "schema": schema,
                "timeout_seconds": timeout_seconds,
                "attributes": {semconv.MASH_INTERACTION_TYPE: interaction_type},
            },
        ),
    )


async def emit_interaction_ack(
    runtime: "AgentRuntime",
    request_id: str,
    session_id: str,
    trace_id: str,
    *,
    interaction_id: str,
    response: Any,
    timed_out: bool = False,
    cancelled: bool = False,
) -> RuntimeEvent:
    """Append the interaction's answer. The first answer stored wins; returns it."""
    payload: dict[str, Any] = {
        "status": EndStatus.CANCELLED.value if cancelled else EndStatus.OK.value,
        "interaction_id": interaction_id,
        "response": response,
    }
    if timed_out:
        payload["timed_out"] = True
    if cancelled:
        payload["cancelled"] = True
    return await append_runtime_event(
        runtime,
        RuntimeEvent(
            request_id=request_id,
            agent_id=runtime.agent_id,
            trace_id=trace_id,
            session_id=session_id,
            event_type=RuntimeEventType.INTERACTION_END.value,
            dedupe_key=f"interaction.ack.{interaction_id}",
            payload=payload,
        ),
    )


async def start_browser_handoff(runtime: "AgentRuntime", request_id: str) -> dict[str, Any]:
    """Get the request's tab ready for a handoff: the host brings it to the front.

    ``{}``, or ``{error}`` when there is no one to hand off to: a workflow
    request, or an agent without browser tools. The live-view link is made
    when someone asks for it on the event, not here.
    """
    if get_workflow_id():
        return {
            "error": (
                "Nobody is watching this workflow run to sign in. Stop and report that "
                "the site needs a sign-in; the next interactive request can do it."
            )
        }
    relay = getattr(runtime, "_browser_tools", None)
    if relay is None:
        return {"error": "This agent has no browser."}
    host_api_url, token = relay
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            response = await client.post(
                f"{host_api_url.rstrip('/')}/browser/handoff",
                json={"request_id": request_id},
                headers={"Authorization": f"Bearer {token}"},
            )
    except httpx.HTTPError as exc:
        return {"error": f"Error reaching the browser: {exc}"}
    if response.status_code != 200:
        return {"error": f"Browser error: {response.text}"}
    return dict(response.json())


async def end_browser_handoff(runtime: "AgentRuntime", request_id: str) -> dict[str, Any]:
    """Revoke the request's live view; the page as the user left it."""
    host_api_url, token = runtime._browser_tools
    try:
        async with httpx.AsyncClient(timeout=180.0) as client:
            response = await client.post(
                f"{host_api_url.rstrip('/')}/browser/handoff/end",
                json={"request_id": request_id},
                headers={"Authorization": f"Bearer {token}"},
            )
    except httpx.HTTPError as exc:
        return {"content": f"Error reaching the browser: {exc}", "is_error": True}
    if response.status_code != 200:
        return {"content": f"Browser error: {response.text}", "is_error": True}
    return dict(response.json())


async def complete_request(
    runtime: "AgentRuntime",
    request_id: str,
    session_id: str,
    trace_id: str,
    turn_payload: dict[str, Any],
) -> None:
    await append_runtime_event(
        runtime,
        RuntimeEvent(
            request_id=request_id,
            agent_id=runtime.agent_id,
            trace_id=trace_id,
            session_id=session_id,
            event_type=RuntimeEventType.INVOKE_AGENT_END.value,
            dedupe_key="request.completed",
            lifecycle=RequestStatus.COMPLETED,
            payload={
                "request_id": request_id,
                "agent_id": runtime.agent_id,
                "session_id": session_id,
                "trace_id": trace_id,
                **dict(turn_payload or {}),
                "status": EndStatus.OK.value,
            },
        ),
    )


async def emit_request_cancelled(
    runtime: "AgentRuntime",
    request_id: str,
    session_id: str | None,
    trace_id: str | None,
) -> None:
    """Append the cancelled ``invoke_agent.end``. The cancel path owns it."""
    await append_runtime_event(
        runtime,
        RuntimeEvent(
            request_id=request_id,
            agent_id=runtime.agent_id,
            trace_id=trace_id,
            session_id=session_id,
            event_type=RuntimeEventType.INVOKE_AGENT_END.value,
            dedupe_key="request.cancelled",
            lifecycle=RequestStatus.CANCELLED,
            payload={
                "request_id": request_id,
                "agent_id": runtime.agent_id,
                "session_id": session_id,
                "status": EndStatus.CANCELLED.value,
                "attributes": {semconv.MASH_REQUEST_STATUS: EndStatus.CANCELLED.value},
            },
        ),
    )


async def fail_request(
    runtime: "AgentRuntime",
    request_id: str,
    session_id: str,
    trace_id: str | None,
    error_payload: dict[str, Any],
) -> None:
    await append_runtime_event(
        runtime,
        RuntimeEvent(
            request_id=request_id,
            agent_id=runtime.agent_id,
            trace_id=trace_id,
            session_id=session_id,
            event_type=RuntimeEventType.INVOKE_AGENT_END.value,
            dedupe_key="request.failed",
            lifecycle=RequestStatus.FAILED,
            payload={
                "request_id": request_id,
                "agent_id": runtime.agent_id,
                "session_id": session_id,
                **dict(error_payload or {}),
                "status": EndStatus.ERROR.value,
                "attributes": {
                    semconv.ERROR_TYPE: str(
                        (error_payload or {}).get("error_type") or "error"
                    ),
                },
            },
        ),
    )
