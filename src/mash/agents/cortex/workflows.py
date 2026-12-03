"""The cortex-build workflow: build one app's Cortex from its turns.

```text
collect (code) -> curate (code, orchestrates cortex-agent) -> write (code)
```

A run builds the Cortex of the app it acts for (``POST /workflow/cortex-build/run``
with ``app_id``). ``collect`` reads the app's Cortex and its new non-workflow
turns with the tools each turn ran. ``curate`` sends them to ``cortex-agent``,
or skips the model when there are no new turns. ``write`` applies the result
in one transaction, as a compare-and-set on the version ``collect`` read.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field

from mash.otel import semconv
from mash.runtime.events import RuntimeEventType
from mash.runtime.events.types import event_attributes
from mash.runtime.structured_output import serialize_structured_output
from mash.workflows import CodeStep, StepContext, WorkflowSpec
from mash.workflows.agents import collect_terminal_payload, post_inline_agent_request

from .context import CortexRuntimeContext
from .models import EntryChange
from .spec import CORTEX_AGENT_ID
from .tools import SEARCH_CORTEX_TOOL_NAME

CORTEX_BUILD_WORKFLOW_ID = "cortex-build"

_MESSAGE_MAX_CHARS = 4_000
_TOOL_ARGUMENTS_MAX_CHARS = 500
_TOOL_RESULT_MAX_CHARS = 1_000
_TOOL_CALLS_PER_TURN = 20
# The whole bundle sent to the curator. Turns past it wait for the next run.
_BUNDLE_MAX_CHARS = 60_000

class CortexBuildInput(BaseModel):
    limit: int = Field(default=200, ge=1, le=1000)


class EntrySource(BaseModel):
    agent_id: str
    session_id: str
    trace_id: str


class BundleEntry(BaseModel):
    entry_id: str
    topic: str
    content: str
    origin: str


class BundleToolCall(BaseModel):
    tool_name: str
    arguments: str
    result: str


class BundleTurn(BaseModel):
    agent_id: str
    session_id: str
    trace_id: str
    created_at: float
    user_message: str
    agent_response: str
    tool_calls: list[BundleToolCall] = Field(default_factory=list)


class CortexBundle(BaseModel):
    app_id: str
    base_version: int
    # created_at of the last turn in the bundle: the watermark after this build
    through: float
    remaining: int
    profile: str
    entries: list[BundleEntry]
    turns: list[BundleTurn]


class CuratedEntry(BaseModel):
    entry_id: str | None
    topic: str
    content: str
    sources: list[EntrySource]


class CuratorOutput(BaseModel):
    profile: str
    upserts: list[CuratedEntry]
    deletes: list[str]


class CortexCuration(BaseModel):
    app_id: str
    base_version: int
    through: float
    remaining: int
    turns_covered: int
    curated: bool
    profile: str
    upserts: list[CuratedEntry]
    deletes: list[str]


class CortexBuildResult(BaseModel):
    app_id: str
    turns_covered: int
    entries_written: int
    entries_deleted: int
    remaining: int


def _clip(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text if len(text) <= limit else text[:limit] + "...[truncated]"


async def _tool_calls(runtime_store: Any, turn: dict[str, Any]) -> list[BundleToolCall]:
    events = await runtime_store.list_events(turn["agent_id"], trace_id=turn["trace_id"])
    arguments: dict[str, Any] = {}
    calls: list[BundleToolCall] = []
    for event in events:
        if event.workflow_id is not None:
            continue
        payload = event.payload or {}
        attributes = event_attributes(payload)
        call_id = str(attributes.get(semconv.GEN_AI_TOOL_CALL_ID) or "")
        if event.event_type == RuntimeEventType.EXECUTE_TOOL_START.value:
            arguments[call_id] = payload.get("arguments") or {}
        elif event.event_type == RuntimeEventType.EXECUTE_TOOL_END.value:
            name = str(attributes.get(semconv.GEN_AI_TOOL_NAME) or "")
            # Cortex's own reads would feed memory back into itself.
            if name == SEARCH_CORTEX_TOOL_NAME or len(calls) >= _TOOL_CALLS_PER_TURN:
                continue
            result = payload.get("result") or {}
            calls.append(
                BundleToolCall(
                    tool_name=name,
                    arguments=_clip(arguments.get(call_id, {}), _TOOL_ARGUMENTS_MAX_CHARS),
                    result=_clip(result.get("content") or "", _TOOL_RESULT_MAX_CHARS),
                )
            )
    return calls


def _build_collect(context: CortexRuntimeContext):
    async def collect(inp: CortexBuildInput, ctx: StepContext) -> CortexBundle:
        app_id = ctx.app_id
        if app_id is None:
            raise RuntimeError("cortex-build builds the run's app; the run has none")
        host = context.require_host()
        snapshot = await context.require_store().load(app_id)
        # cortex-agent keeps the default store, so this is the host's shared
        # memory store, which holds every such agent's turns.
        memory_store = host.get_memory_store(CORTEX_AGENT_ID)
        runtime_store = host.get_runtime_store()
        if memory_store is None or runtime_store is None:
            raise RuntimeError("cortex-build requires the host's shared stores")
        turns = await memory_store.list_app_turns(
            app_id, after=snapshot.built_through, limit=inp.limit
        )
        total = await memory_store.count_app_turns(app_id, after=snapshot.built_through)

        bundle_turns: list[BundleTurn] = []
        used = 0
        for turn in turns:
            bundle_turn = BundleTurn(
                agent_id=turn["agent_id"],
                session_id=turn["session_id"],
                trace_id=turn["trace_id"],
                created_at=turn["created_at"],
                user_message=_clip(turn["user_message"], _MESSAGE_MAX_CHARS),
                agent_response=_clip(turn["agent_response"], _MESSAGE_MAX_CHARS),
                tool_calls=await _tool_calls(runtime_store, turn),
            )
            size = len(bundle_turn.model_dump_json())
            if bundle_turns and used + size > _BUNDLE_MAX_CHARS:
                break
            bundle_turns.append(bundle_turn)
            used += size

        return CortexBundle(
            app_id=app_id,
            base_version=snapshot.version,
            through=bundle_turns[-1].created_at if bundle_turns else snapshot.built_through,
            remaining=total - len(bundle_turns),
            profile=snapshot.profile,
            entries=[
                BundleEntry(
                    entry_id=entry.entry_id,
                    topic=entry.topic,
                    content=entry.content,
                    origin=entry.origin,
                )
                for entry in snapshot.entries
            ],
            turns=bundle_turns,
        )

    return collect


def _build_curate(context: CortexRuntimeContext):
    async def curate(inp: CortexBundle, ctx: StepContext) -> CortexCuration:
        passthrough = dict(
            app_id=inp.app_id,
            base_version=inp.base_version,
            through=inp.through,
            remaining=inp.remaining,
            turns_covered=len(inp.turns),
        )
        if not inp.turns:
            return CortexCuration(
                **passthrough, curated=False, profile=inp.profile, upserts=[], deletes=[]
            )
        host = context.require_host()
        message = json.dumps(
            {
                "profile_max_chars": context.settings.profile_max_chars,
                "profile": inp.profile,
                "entries": [entry.model_dump() for entry in inp.entries],
                "turns": [turn.model_dump() for turn in inp.turns],
            },
            ensure_ascii=True,
        )
        # The request id is fixed by run, step and attempt, so this step
        # running again after a crash reattaches to the same curator request.
        request_id = await post_inline_agent_request(
            host,
            agent_id=CORTEX_AGENT_ID,
            message=message,
            structured_output=serialize_structured_output(CuratorOutput),
            workflow_id=CORTEX_BUILD_WORKFLOW_ID,
            workflow_run_id=ctx.run_id,
            task_id="curate",
            session_id=f"cortex:{ctx.run_id}",
            app_id=inp.app_id,
            policy_id=ctx.policy_id,
            policy=ctx.policy,
            tick=ctx.tick,
            attempt=ctx.attempt,
        )
        payload = await collect_terminal_payload(host, CORTEX_AGENT_ID, request_id)
        structured = (payload.get("response") or {}).get("structured_output")
        if not isinstance(structured, dict):
            raise RuntimeError("cortex-agent completed without structured output")
        output = CuratorOutput.model_validate(structured)
        return CortexCuration(
            **passthrough,
            curated=True,
            profile=output.profile,
            upserts=output.upserts,
            deletes=output.deletes,
        )

    return curate


def _build_write(context: CortexRuntimeContext):
    async def write(inp: CortexCuration, ctx: StepContext) -> CortexBuildResult:
        result = {
            "app_id": inp.app_id,
            "turns_covered": inp.turns_covered,
            "remaining": inp.remaining,
        }
        if not inp.curated:
            return CortexBuildResult(**result, entries_written=0, entries_deleted=0)
        max_chars = context.settings.profile_max_chars
        applied = await context.require_store().apply_build(
            app_id=inp.app_id,
            run_id=ctx.run_id,
            base_version=inp.base_version,
            built_through=inp.through,
            profile=inp.profile.strip()[:max_chars],
            upserts=[
                EntryChange(
                    entry_id=entry.entry_id,
                    topic=entry.topic,
                    content=entry.content,
                    sources=[source.model_dump() for source in entry.sources],
                )
                for entry in inp.upserts
            ],
            deletes=list(inp.deletes),
            result=result,
        )
        return CortexBuildResult(**applied)

    return write


def build_cortex_build_workflow(context: CortexRuntimeContext) -> WorkflowSpec:
    return WorkflowSpec(
        workflow_id=CORTEX_BUILD_WORKFLOW_ID,
        input_model=CortexBuildInput,
        steps=[
            CodeStep(
                step_id="collect",
                run=_build_collect(context),
                input=CortexBuildInput,
                output=CortexBundle,
            ),
            CodeStep(
                step_id="curate",
                run=_build_curate(context),
                input=CortexBundle,
                output=CortexCuration,
                agent_ids=[CORTEX_AGENT_ID],
            ),
            CodeStep(
                step_id="write",
                run=_build_write(context),
                input=CortexCuration,
                output=CortexBuildResult,
            ),
        ],
    )


__all__ = [
    "CORTEX_BUILD_WORKFLOW_ID",
    "CortexBuildInput",
    "CortexBuildResult",
    "CuratorOutput",
    "build_cortex_build_workflow",
]
