"""The cortex-build workflow: build one app's Cortex from its turns.

```text
collect (code) -> curate (code, orchestrates cortex-agent) -> write (code)
```

A run builds the Cortex of the app it acts for (``POST /workflow/cortex-build/run``
with ``app_id``). ``collect`` reads the app's Cortex and its new non-workflow
turns, with the user's answers to AskUser and the names of the tools each turn
ran, and the user messages earlier builds covered. ``curate`` sends them to ``cortex-agent``,
or skips the model when there are no new turns. ``write`` applies the result
in one transaction, as a compare-and-set on the version ``collect`` read.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field

from mash.otel import semconv
from mash.runtime.events import RuntimeEventType
from mash.runtime.events.types import event_attributes
from mash.runtime.structured_output import serialize_structured_output
from mash.tools.ask_user import AskUserTool
from mash.workflows import CodeStep, StepContext, WorkflowSpec
from mash.workflows.agents import collect_terminal_payload, post_inline_agent_request

from .context import CortexRuntimeContext
from .models import EntryChange
from .spec import CORTEX_AGENT_ID

CORTEX_BUILD_WORKFLOW_ID = "cortex-build"

_MESSAGE_MAX_CHARS = 4_000
_RESPONSE_MAX_CHARS = 1_000
_QUESTION_MAX_CHARS = 1_000
# The new turns sent to the curator. Turns past it wait for the next run.
_BUNDLE_MAX_CHARS = 60_000
# User messages earlier builds covered, sent again so a build can see a request
# that keeps coming back.
_EARLIER_MESSAGES = 300
_EARLIER_MESSAGE_MAX_CHARS = 500
_EARLIER_MAX_CHARS = 40_000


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
    updated_at: float


class BundleAnswer(BaseModel):
    question: str
    answer: str


class BundleMessage(BaseModel):
    agent_id: str
    session_id: str
    trace_id: str
    created_at: float
    user_message: str


class BundleTurn(BaseModel):
    agent_id: str
    session_id: str
    trace_id: str
    created_at: float
    user_message: str
    agent_response: str
    user_answers: list[BundleAnswer] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)


class CortexBundle(BaseModel):
    app_id: str
    base_version: int
    # created_at of the last turn in the bundle: the watermark after this build
    through: float
    remaining: int
    profile: str
    entries: list[BundleEntry]
    earlier_messages: list[BundleMessage] = Field(default_factory=list)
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
    # A scheduled workflow's last step must output it. A build has nothing to
    # report to a conversation.
    notify: bool = False


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def _dated(record: BaseModel, field: str) -> dict[str, Any]:
    """A record for the curator, with the timestamp in ``field`` as a UTC date."""
    data = record.model_dump()
    return {**data, field: _iso(data[field])}


def _clip(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text if len(text) <= limit else text[:limit] + "...[truncated]"


async def _tools_and_answers(
    runtime_store: Any, turn: dict[str, Any]
) -> tuple[list[str], list[BundleAnswer]]:
    """The names of the tools a turn ran, and what the user answered to AskUser.

    An answer is the user's own words, so it is kept however many tools the
    turn ran. Other tools' arguments and results are left out: they are what
    an agent looked up, and they would crowd out what the user said.
    """
    events = await runtime_store.list_events(turn["agent_id"], trace_id=turn["trace_id"])
    questions: dict[str, str] = {}
    names: dict[str, None] = {}
    answers: list[BundleAnswer] = []
    for event in events:
        if event.workflow_id is not None:
            continue
        payload = event.payload or {}
        attributes = event_attributes(payload)
        name = str(attributes.get(semconv.GEN_AI_TOOL_NAME) or "")
        call_id = str(attributes.get(semconv.GEN_AI_TOOL_CALL_ID) or "")
        if event.event_type == RuntimeEventType.EXECUTE_TOOL_START.value:
            if name == AskUserTool.name:
                arguments = payload.get("arguments") or {}
                questions[call_id] = str(arguments.get("question") or "")
        elif event.event_type == RuntimeEventType.EXECUTE_TOOL_END.value:
            if name != AskUserTool.name:
                names[name] = None
                continue
            result = payload.get("result") or {}
            answer = str(result.get("content") or "").strip()
            timed_out = (result.get("metadata") or {}).get("timed_out")
            if answer and not timed_out and not result.get("is_error"):
                answers.append(
                    BundleAnswer(
                        question=_clip(questions.get(call_id, ""), _QUESTION_MAX_CHARS),
                        answer=_clip(answer, _MESSAGE_MAX_CHARS),
                    )
                )
    return list(names), answers


def _message_once(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows, with a message several agents worked on kept on its first only."""
    seen: set[str] = set()
    kept = []
    for row in rows:
        row = dict(row)
        root = row.pop("root_request_id", None)
        if root and root in seen:
            row["user_message"] = ""
        elif root:
            seen.add(root)
        kept.append(row)
    return kept


async def _earlier_messages(
    memory_store: Any, app_id: str, through: float
) -> list[BundleMessage]:
    """The user's latest messages that earlier builds covered, oldest first."""
    if through <= 0:
        return []
    rows = await memory_store.list_app_messages(
        app_id, through=through, limit=_EARLIER_MESSAGES
    )
    kept: list[BundleMessage] = []
    used = 0
    messages = [row for row in _message_once(rows) if row["user_message"]]
    for row in reversed(messages):
        message = BundleMessage(
            **{**row, "user_message": _clip(row["user_message"], _EARLIER_MESSAGE_MAX_CHARS)}
        )
        used += len(message.model_dump_json())
        if used > _EARLIER_MAX_CHARS:
            break
        kept.append(message)
    return kept[::-1]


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
        for turn in _message_once(turns):
            tools, answers = await _tools_and_answers(runtime_store, turn)
            bundle_turn = BundleTurn(
                agent_id=turn["agent_id"],
                session_id=turn["session_id"],
                trace_id=turn["trace_id"],
                created_at=turn["created_at"],
                user_message=_clip(turn["user_message"], _MESSAGE_MAX_CHARS),
                agent_response=_clip(turn["agent_response"], _RESPONSE_MAX_CHARS),
                user_answers=answers,
                tools=tools,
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
                    updated_at=entry.updated_at,
                )
                for entry in snapshot.entries
            ],
            earlier_messages=(
                await _earlier_messages(memory_store, app_id, snapshot.built_through)
                if bundle_turns
                else []
            ),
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
                "built_at": _iso(time.time()),
                "profile_max_chars": context.settings.profile_max_chars,
                "profile": inp.profile,
                "entries": [_dated(entry, "updated_at") for entry in inp.entries],
                "earlier_messages": [_dated(m, "created_at") for m in inp.earlier_messages],
                "turns": [_dated(turn, "created_at") for turn in inp.turns],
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
