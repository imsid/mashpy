"""The companion's request: route one user message, then stop.

The companion runs no agent loop. For each message its request:

1. reads the board and records the position it read
   (``mash.context_load.end``). The board is compacted after a turn ends,
   not here (``EventService``).
2. classifies the message with one structured output call whose only field
   is an enum of the host's agent ids, workflow ids, ``compose``, ``runs``,
   ``about`` and ``unclear`` (``chat.end`` 0, with the choice)
3. acts on the choice:
   - an agent: starts that agent's request in this session, with an id
     derived from this request's and the choice in its ``parent.route``, and
     ends with ``routed`` (agent and request) in its response metadata. The
     host follows the routed request for the event.
   - a workflow: fills the input with a second structured output call
     (``chat.end`` 1), asks the user for required fields it could not fill,
     starts the run, writes one board entry saying so, and ends. The run
     reports back to this session with an exit event when it ends.
   - ``compose``: writes a workflow from the host's agents and code steps with
     a second structured output call (``chat.end`` 1), checks it, retries once
     with the error (``chat.end`` 2), asks for required input it could not
     fill, starts it like a workflow route, and ends
   - ``runs``: ends with this session's workflow runs, with no model call
   - ``schedule``: picks one of this session's open schedules and an edit,
     pause, resume or cancel with a second structured output call
     (``chat.end`` 1), applies it through the relay, writes one board entry
     saying so, and ends
   - ``about``: ends with the host's agent and workflow descriptions
   - ``unclear``: asks the user to pick an agent, then routes to it

An event that names an agent (``route_to`` in the request metadata) is not
classified either: the companion routes it to that agent with no model call
and no board read, ``picked_by`` ``caller``.

A request for a run's exit event (``source`` ``workflow``) is not classified:
the companion writes a report on the run with one structured output call
(``chat.end`` 0) from the board and the run as the event left it, writes a
board entry with the exit line and the report, and ends with the report.

Each step records its output as events with dedupe keys and each question's
id is derived from its place in the request, so a recovered request reads its
choice, its answers and its workflow run back instead of repeating them. The
companion writes a board entry only for a run it starts or reports on and for
a schedule it changes.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import TYPE_CHECKING, Any

from ...core.llm.types import LLMContentBlock, LLMMessage, LLMRequest
from ...logging import bound_trace_id
from ...memory.board import entry_tokens, render_board
from ...memory.store import WORKFLOW_REPORT, WORKFLOW_RESULT
from ...otel import semconv
from ...runtime.client import WorkflowDefinitionRefusedError, WorkflowInputError
from ...tools.ask_user import ASK_USER_DEFAULT_TIMEOUT_SECONDS
from ..errors import retry_transient
from ..events import RuntimeEvent, RuntimeEventType
from ..events.types import EndStatus
from ..requests import SOURCE_WORKFLOW, app_id_from_request_metadata, append_runtime_event
from .steps import complete_request, start_request_trace

if TYPE_CHECKING:
    from .loop import RequestRun

# A routed request's id is derived from the companion's, so a recovered
# companion request resubmits the same id and gets back the request it started.
ROUTE_NAMESPACE = uuid.UUID("9d3e7b21-6a4f-4c58-b0e2-7f1a3c9d5e86")


def routed_request_id(request_id: str) -> str:
    """The id of the agent request the companion's ``request_id`` routes to."""
    return str(uuid.uuid5(ROUTE_NAMESPACE, f"{request_id}:route"))


def _recorded(events: list[RuntimeEvent], dedupe_key: str) -> RuntimeEvent | None:
    return next((e for e in events if e.dedupe_key == dedupe_key), None)


def _usage(response: Any) -> dict[str, int]:
    usage = getattr(response, "usage", None)
    input_tokens = int(getattr(usage, "input_tokens", None) or 0)
    output_tokens = int(getattr(usage, "output_tokens", None) or 0)
    context = getattr(usage, "context_tokens", None)
    return {
        "input": input_tokens,
        "output": output_tokens,
        "context": int(context) if context is not None else input_tokens + output_tokens,
    }


class Router:
    """One companion request's route, over its ``RequestRun``."""

    def __init__(self, run: "RequestRun") -> None:
        from mash.agents.companion import COMPANION_AGENT_ID

        self.run = run
        self.runtime = run.runtime
        self.metadata = run.request_metadata
        self.access = self.runtime.get_host_access()
        # The host's members, from the host this process built: the
        # companion routes among every agent and workflow the app added.
        members = self.access.members() if self.access is not None else {}
        self.agent_ids = [str(a) for a in members.get("agents") or []]
        self.workflow_ids = [str(w) for w in members.get("workflows") or []]
        self.companion_id = COMPANION_AGENT_ID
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

    # --- model calls -------------------------------------------------------------

    async def _structured_call(
        self, *, loop_index: int, system: str, text: str, schema: dict[str, Any], key: str
    ) -> dict[str, Any]:
        """One structured output call, recorded on ``chat.end``; its decoded object.

        A recovered request reads the recorded output instead of calling again.
        """
        done = _recorded(self.events, f"route.{key}.completed")
        if done is not None:
            return dict((done.payload or {}).get("output") or {})
        llm = self.runtime.agent.llm
        config = self.runtime.agent.config
        attributes = {
            semconv.GEN_AI_OPERATION_NAME: semconv.OP_CHAT,
            semconv.GEN_AI_PROVIDER_NAME: str(getattr(llm, "provider_name", "unknown")),
            semconv.GEN_AI_REQUEST_MODEL: str(llm.model),
        }
        await self._append(
            RuntimeEventType.CHAT_START.value,
            f"route.{key}.started",
            {"attributes": attributes},
            loop_index=loop_index,
            step_key=f"chat.start.{loop_index}",
        )
        request = LLMRequest(
            model=llm.model,
            system=system,
            messages=[LLMMessage(role="user", content=[LLMContentBlock.text(text)])],
            tools=[],
            max_tokens=config.max_tokens,
            temperature=0.0,
            provider_options={**config.provider_options, "structured_output": schema},
        )
        response = await retry_transient(lambda: llm.send(request))
        if response.stop_reason in {"max_tokens", "refusal", "error"}:
            raise RuntimeError(f"the companion's {key} call stopped: {response.stop_reason}")
        try:
            output = json.loads(response.text)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"the companion's {key} call returned invalid JSON: {exc.msg}") from exc
        if not isinstance(output, dict):
            raise RuntimeError(f"the companion's {key} call must return a JSON object")
        usage = _usage(response)
        await self._append(
            RuntimeEventType.CHAT_END.value,
            f"route.{key}.completed",
            {
                "status": EndStatus.OK.value,
                "output": output,
                "context_tokens": usage["context"],
                "attributes": {**attributes, **semconv.usage_attributes(usage)},
            },
            loop_index=loop_index,
            step_key=f"chat.end.{loop_index}",
        )
        return output

    def _context_tokens(self) -> int:
        """The size of the request's last model call: a workflow entry's tokens."""
        ends = [
            e for e in self.events if e.event_type == RuntimeEventType.CHAT_END.value
        ]
        if not ends:
            return 0
        last = max(ends, key=lambda e: int(e.loop_index or 0))
        return int((last.payload or {}).get("context_tokens") or 0)

    # --- the route ---------------------------------------------------------------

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

    def _agents(self) -> list[tuple[str, Any]]:
        return [(a, self.access.get_agent_metadata(a)) for a in self.agent_ids]

    def _workflows(self) -> list[Any]:
        get_workflow = getattr(self.access, "get_workflow", None)
        workflows = []
        for workflow_id in self.workflow_ids:
            workflow = get_workflow(workflow_id) if get_workflow is not None else None
            if workflow is None:
                raise RuntimeError(f"workflow '{workflow_id}' is not registered in this process")
            workflows.append(workflow)
        return workflows

    async def route(self) -> None:
        from mash.agents.companion.classifier import (
            ABOUT,
            CLASSIFIER_PROMPT,
            COMPOSE,
            RUNS,
            SCHEDULE,
            UNCLEAR,
            about_text,
            classifier_input,
            classifier_schema,
            route_choices,
            unclear_prompt,
        )

        run = self.run
        if self.access is None or not self.agent_ids:
            raise RuntimeError("the companion routes only to the host's agents, and it has none")
        # The poster named the agent: route to it; that agent reads the board.
        route_to = self.metadata.get("route_to")
        if route_to:
            if route_to not in self.agent_ids:
                raise RuntimeError(f"agent '{route_to}' is not one of the host's agents")
            await self._route_to_agent(str(route_to), "caller")
            return
        self.events = await self.runtime.runtime_store.list_request_events(run.request_id)
        entries = await self._load_board()
        board = render_board(entries)
        # A run's exit event is not a request to route: the companion reports on it.
        if self.metadata.get("source") == SOURCE_WORKFLOW:
            await self._report(board)
            return
        agents = self._agents()
        workflows = self._workflows()
        choices = route_choices(self.agent_ids, self.workflow_ids)
        output = await self._structured_call(
            loop_index=0,
            system=CLASSIFIER_PROMPT,
            text=classifier_input(agents=agents, workflows=workflows, board=board, message=run.message),
            schema=classifier_schema(choices),
            key="classify",
        )
        self.events = await self.runtime.runtime_store.list_request_events(run.request_id)
        choice = str(output.get("route") or "")
        if choice not in choices:
            raise RuntimeError(f"the classifier answered '{choice}', which is not a route")
        picked_by = "classifier"
        if choice == UNCLEAR:
            _, response, timed_out = await run._run_interaction(
                loop_index=0,
                interaction_type="choice",
                prompt=unclear_prompt(),
                options=list(self.agent_ids),
                timeout_seconds=ASK_USER_DEFAULT_TIMEOUT_SECONDS,
                step_prefix="route.pick",
            )
            picked = [str(item) for item in response or [] if str(item) in self.agent_ids]
            if timed_out or not picked:
                await self._complete("No agent was picked, so I did not pass the message on.")
                return
            choice, picked_by = picked[0], "user"
        if choice == ABOUT:
            await self._complete(about_text(agents, workflows))
            return
        if choice == RUNS:
            await self._runs()
            return
        if choice == SCHEDULE:
            await self._change_schedule(board)
            return
        if choice == COMPOSE:
            await self._compose(agents, workflows, board)
            return
        if choice in self.workflow_ids:
            await self._run_workflow(workflows[self.workflow_ids.index(choice)], board)
            return
        await self._route_to_agent(choice, picked_by)

    async def _route_to_agent(self, agent_id: str, picked_by: str) -> None:
        run = self.run
        metadata = self.metadata
        request_id = routed_request_id(run.request_id)
        route = {"choice": agent_id, "picked_by": picked_by}
        parent: dict[str, Any] = {
            "kind": "conversation",
            "request_id": run.request_id,
            "agent_id": self.companion_id,
            "session_id": run.session_id,
            "started_by": self.companion_id,
            "parent_request_id": run.request_id,
            "route": route,
        }
        if metadata.get("event_session_id"):
            parent["event_session_id"] = metadata["event_session_id"]
        if metadata.get("source"):
            parent["source"] = metadata["source"]
        # A cancel that came while the companion classified stops it here,
        # before it starts a request no one would cancel.
        run._check_cancelled()
        client = self.access.get_client(agent_id)
        await retry_transient(
            lambda: client.post_request(
                run.message,
                session_id=run.session_id,
                structured_output=metadata.get("structured_output_request"),
                metadata=metadata.get("metadata") or None,
                request_id=request_id,
                context=metadata.get("context"),
                parent=parent,
            )
        )
        await self._complete(
            "", {"routed": {"agent_id": agent_id, "request_id": request_id, "picked_by": picked_by}}
        )

    async def _ask_fields(
        self, fields: list[tuple[str, str]], question: Any, coerce: Any
    ) -> dict[str, Any] | str:
        """Ask the user for each missing field; the answers, or the field it lacks."""
        run = self.run
        answers: dict[str, Any] = {}
        for index, (name, description) in enumerate(fields):
            _, answer, timed_out = await run._run_interaction(
                loop_index=1,
                interaction_type="info",
                prompt=question(name, description),
                options=None,
                timeout_seconds=ASK_USER_DEFAULT_TIMEOUT_SECONDS,
                step_prefix=f"route.field.{index}",
            )
            if timed_out or not str(answer or "").strip():
                return name
            answers[name] = coerce(name, str(answer))
        return answers

    async def _run_workflow(self, workflow: Any, board: str) -> None:
        from mash.agents.companion.classifier import (
            WORKFLOW_INPUT_PROMPT,
            _workflow_name,
            coerce_answer,
            field_question,
            missing_fields,
            refused_reply,
            started_reply,
            workflow_input_message,
            workflow_input_schema,
        )

        run = self.run
        schema = workflow_input_schema(workflow)
        values: dict[str, Any] = {}
        if schema is not None:
            values = await self._structured_call(
                loop_index=1,
                system=WORKFLOW_INPUT_PROMPT,
                text=workflow_input_message(workflow, board, run.message),
                schema=schema,
                key="workflow_input",
            )
            self.events = await self.runtime.runtime_store.list_request_events(run.request_id)
        answers = await self._ask_fields(
            missing_fields(workflow, values),
            lambda name, description: field_question(workflow, name, description),
            lambda name, answer: coerce_answer(workflow, name, answer),
        )
        if isinstance(answers, str):
            await self._complete(
                f"I did not run {workflow.workflow_id}: it needs {answers}, which I don't have."
            )
            return
        workflow_input = {k: v for k, v in {**values, **answers}.items() if v is not None}
        name, _ = _workflow_name(workflow)
        relay = self.access.get_workflow_client()
        try:
            started = await relay.post_workflow_run(
                workflow.workflow_id,
                parent_request_id=run.request_id,
                workflow_input=workflow_input,
                dedup_key=f"{run.request_id}-route",
            )
        except WorkflowInputError as exc:
            await self._complete(refused_reply(name, workflow.workflow_id, {"input": exc.errors}))
            return
        await self._record_start(
            workflow.workflow_id, started, workflow_input,
            started_reply(name, workflow.workflow_id, started, workflow_input),
        )

    async def _compose(self, agents: list[tuple[str, Any]], workflows: list[Any], board: str) -> None:
        """Write a workflow for the message, check it, and start or schedule it."""
        from mash.agents.companion.classifier import (
            COMPOSE_PROMPT,
            ComposeError,
            code_step_refs,
            coerce_schema_answer,
            compose_input,
            compose_schema,
            composed_plan,
            schema_missing_fields,
            scheduled_reply,
            started_reply,
        )
        from mash.workflows.definition import (
            DefinitionError,
            WorkflowDefinition,
            validate_definition,
        )
        from mash.workflows.schedule import validate_schedule

        run = self.run
        refs = code_step_refs(workflows)
        registry = _AccessRegistry(self.access)
        error: str | None = None
        plan: dict[str, Any] | None = None
        for attempt, key in enumerate(("compose", "compose.retry")):
            output = await self._structured_call(
                loop_index=1 + attempt,
                system=COMPOSE_PROMPT,
                text=compose_input(
                    agents=agents, refs=refs, board=board, message=run.message, error=error
                ),
                schema=compose_schema(self.agent_ids, list(refs)),
                key=key,
            )
            self.events = await self.runtime.runtime_store.list_request_events(run.request_id)
            # The schedule's until is counted from when the plan was recorded.
            recorded = _recorded(self.events, f"route.{key}.completed")
            now = float(recorded.created_at) if recorded is not None else time.time()
            try:
                candidate = composed_plan(output, refs, now=now)
                if candidate["schedule"] is not None:
                    validate_schedule(
                        candidate["schedule"]["cron"], candidate["schedule"]["until"], now=now
                    )
                validate_definition(
                    WorkflowDefinition.model_validate(candidate["definition"]),
                    registry,
                    has_agent=lambda agent_id: agent_id in self.agent_ids,
                    scheduled=candidate["schedule"] is not None,
                )
            except (ComposeError, DefinitionError, ValueError) as exc:
                error = str(exc)
                continue
            plan = candidate
            break
        if plan is None:
            await self._complete(f"I couldn't build a workflow for that: {error}")
            return
        definition = plan["definition"]
        workflow_id = definition["workflow_id"]
        values = dict(plan["input"])
        answers = await self._ask_fields(
            schema_missing_fields(definition.get("input_schema"), values),
            lambda name, description: (
                f"To run this I need {name}: {description}"
                if description and description != name
                else f"To run this I need {name}."
            ),
            lambda name, answer: coerce_schema_answer(definition.get("input_schema"), name, answer),
        )
        if isinstance(answers, str):
            await self._complete(f"I did not start the workflow: it needs {answers}, which I don't have.")
            return
        workflow_input = {k: v for k, v in {**values, **answers}.items() if v is not None}
        relay = self.access.get_workflow_client()
        schedule = plan["schedule"]
        try:
            if schedule is None:
                started = await relay.post_composed_run(
                    definition,
                    parent_request_id=run.request_id,
                    workflow_input=workflow_input,
                    max_attempts=plan["max_attempts"],
                    dedup_key=f"{run.request_id}-route",
                )
            else:
                started = await relay.post_composed_schedule(
                    definition,
                    parent_request_id=run.request_id,
                    workflow_input=workflow_input,
                    cron=schedule["cron"],
                    until=schedule["until"],
                    run_now=schedule["run_now"],
                    max_attempts=plan["max_attempts"],
                    dedup_key=f"{run.request_id}-route",
                )
        except (WorkflowInputError, WorkflowDefinitionRefusedError) as exc:
            detail = exc.errors if isinstance(exc, WorkflowInputError) else str(exc)
            await self._complete(f"I couldn't start the workflow I built: {detail}")
            return
        text = (
            started_reply(workflow_id, workflow_id, started, workflow_input)
            if schedule is None
            else scheduled_reply(workflow_id, started, workflow_input)
        )
        await self._record_start(workflow_id, started, workflow_input, text, definition=definition)

    async def _record_start(
        self,
        workflow_id: str,
        started: dict[str, Any],
        workflow_input: dict[str, Any],
        text: str,
        *,
        definition: dict[str, Any] | None = None,
    ) -> None:
        """Write the started run's or schedule's board entry and end with ``text``."""
        metadata: dict[str, Any] = {
            "type": WORKFLOW_RESULT,
            "workflow_id": workflow_id,
            "input": workflow_input,
            "status": started.get("status"),
        }
        started_ids: dict[str, Any] = {"workflow_id": workflow_id, "status": started.get("status")}
        if started.get("schedule_id"):
            for key in ("schedule_id", "cron", "until", "next_fire_at"):
                metadata[key] = started.get(key)
            started_ids["schedule_id"] = started.get("schedule_id")
        else:
            metadata["run_id"] = started.get("run_id")
            started_ids["run_id"] = started.get("run_id")
        if definition is not None:
            metadata["definition"] = definition
        await self._write_entry(text, metadata)
        await self._complete(text, {"workflow_run": started_ids})

    async def _report(self, board: str) -> None:
        """Report on the run or schedule whose event this request answers, and end.

        One structured call writes the report from the board and the run as
        its exit event left it; the board entry holds the exit line and the
        report, so the next turn can follow up on it.
        """
        from mash.agents.companion.classifier import (
            REPORT_PROMPT,
            _workflow_name,
            report_input,
            report_schema,
            schedule_id_of,
        )

        exit_event = dict(self.metadata.get("metadata") or {})
        workflow_id = str(exit_event.get("workflow_id") or "")
        workflow = self.access.get_workflow(workflow_id) if workflow_id else None
        # A composed workflow is on no registry; its id is its name.
        name = _workflow_name(workflow)[0] if workflow is not None else workflow_id
        output = await self._structured_call(
            loop_index=0,
            system=REPORT_PROMPT,
            text=report_input(name=name, exit_event=exit_event, board=board),
            schema=report_schema(),
            key="report",
        )
        self.events = await self.runtime.runtime_store.list_request_events(self.run.request_id)
        text = str(output.get("report") or "").strip()
        if not text:
            raise RuntimeError("the companion's report call returned no report")
        report = {
            "workflow_id": workflow_id,
            "run_id": exit_event.get("run_id"),
            "status": exit_event.get("status"),
            "schedule_id": schedule_id_of(exit_event),
        }
        await self._write_entry(text, {"type": WORKFLOW_REPORT, **report})
        await self._complete(text, {"workflow_report": report})

    async def _write_entry(self, text: str, metadata: dict[str, Any]) -> None:
        """Write the companion's board entry for this request: its message and ``text``.

        Saved again on a recovered request, it inserts nothing.
        """
        run = self.run
        metadata = dict(metadata)
        if self.metadata.get("source"):
            metadata["source"] = self.metadata["source"]
        await self.runtime.store.append_entry(
            trace_id=str(run.trace_id),
            session_id=run.session_id,
            agent_id=self.companion_id,
            user_message=run.message,
            agent_response=text,
            signals={},
            context_tokens=self._context_tokens(),
            tokens=entry_tokens(
                agent_id=self.companion_id,
                user_message=run.message,
                agent_response=text,
                metadata=metadata,
            ),
            metadata=metadata,
            app_id=app_id_from_request_metadata(self.metadata),
        )

    async def _runs(self) -> None:
        from mash.agents.companion.classifier import runs_text

        relay = self.access.get_workflow_client()
        runs = await retry_transient(
            lambda: relay.list_session_runs(parent_request_id=self.run.request_id)
        )
        schedules = await retry_transient(
            lambda: relay.list_session_schedules(parent_request_id=self.run.request_id)
        )
        await self._complete(runs_text(runs, schedules))

    async def _change_schedule(self, board: str) -> None:
        """Edit, pause, resume or cancel one of this conversation's open schedules.

        One structured call picks the schedule and the change; the relay
        applies it as this request, so only this conversation's schedules
        can change. A change writes a board entry so later turns see it.
        """
        from mash.agents.companion.classifier import (
            SCHEDULE_PROMPT,
            schedule_changed_reply,
            schedule_edit_args,
            schedule_input,
            schedule_schema,
        )
        from mash.runtime.client import AgentClientError
        from mash.tools.workflow_runs import schedule_changes

        run = self.run
        relay = self.access.get_workflow_client()
        schedules = await retry_transient(
            lambda: relay.list_session_schedules(parent_request_id=run.request_id)
        )
        open_schedules = [s for s in schedules if s.get("status") in ("active", "paused")]
        if not open_schedules:
            await self._complete("This conversation has no open workflow schedules to change.")
            return
        output = await self._structured_call(
            loop_index=1,
            system=SCHEDULE_PROMPT,
            text=schedule_input(schedules=open_schedules, board=board, message=run.message),
            schema=schedule_schema([str(s.get("schedule_id")) for s in open_schedules]),
            key="schedule",
        )
        self.events = await self.runtime.runtime_store.list_request_events(run.request_id)
        action = str(output.get("action") or "")
        schedule_id = str(output.get("schedule_id") or "")
        if action == "none" or not schedule_id:
            await self._complete(
                str(output.get("reply") or "").strip()
                or "Which schedule do you mean, and what should change?"
            )
            return
        try:
            if action == "edit":
                args = schedule_edit_args(output)
                # The end is counted from when the change was decided.
                recorded = _recorded(self.events, "route.schedule.completed")
                now = float(recorded.created_at) if recorded is not None else time.time()
                changes = args if isinstance(args, str) else schedule_changes(args, now=now)
                if isinstance(changes, str):
                    await self._complete(f"I didn't change the schedule: {changes}.")
                    return
                changed = await retry_transient(
                    lambda: relay.edit_session_schedule(
                        schedule_id, changes, parent_request_id=run.request_id
                    )
                )
            else:
                changed = await retry_transient(
                    lambda: relay.change_session_schedule(
                        schedule_id, action, parent_request_id=run.request_id
                    )
                )
        except WorkflowInputError as exc:
            await self._complete(f"I didn't change the schedule: its input was refused: {exc.errors}")
            return
        except AgentClientError as exc:
            await self._complete(f"I didn't change the schedule: {exc}")
            return
        text = schedule_changed_reply(action, changed)
        await self._write_entry(
            text,
            {
                "workflow_schedule": {
                    "schedule_id": changed.get("schedule_id"),
                    "workflow_id": changed.get("workflow_id"),
                    "action": action,
                    "status": changed.get("status"),
                    "cron": changed.get("cron"),
                    "until": changed.get("until"),
                }
            },
        )
        await self._complete(
            text, {"workflow_schedule": {"schedule_id": changed.get("schedule_id"), "action": action}}
        )


class _AccessRegistry:
    """The registry view ``validate_definition`` reads, over the host access."""

    def __init__(self, access: Any) -> None:
        self._access = access

    def get(self, workflow_id: str) -> Any:
        workflow = self._access.get_workflow(workflow_id)
        if workflow is None:
            raise KeyError(f"workflow '{workflow_id}' is not registered")
        return workflow


async def run_route(run: "RequestRun") -> None:
    """Route the companion request ``run``: its whole life, new or recovered."""
    run.trace_id = await start_request_trace(
        run.runtime, run.request_id, run.session_id, run.message
    )
    with bound_trace_id(run.trace_id):
        await Router(run).route()


__all__ = ["Router", "routed_request_id", "run_route"]
